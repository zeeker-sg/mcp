"""SRCH-2 — report coverage even when there are no rows (acceptance row 05).

"Test successful zero, one missing index, failed metadata, passage timeout,
all unavailable, malformed query and clipped top-k. Assert exactly one outcome
per planned target. A timed-out zero is never complete. Verify counter parity
for legacy calls."

Drives the real `search` tool through the in-memory MCP client against an
upstream that plays the whole reviewed catalog (index sidecars included — no
test here depends on the FTS-sidecar shim), in every ranking mode.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import random
import sys

import pytest
import structlog
from structlog.testing import capture_logs

from mcp_zeeker import config
from mcp_zeeker.core.search_plan import build_search_plan
from tests.perf.catalog_upstream import (
    PASSAGE,
    RECORD,
    UPSTREAM_ERROR_MARKER,
    CatalogUpstream,
    catalog_env,
)
from tests.perf.harness import freeze_retrieved_at

pytestmark = pytest.mark.strict_fts_index

RANKINGS = ["legacy", "bm25", "bm25_rrf"]
RANKED = ["bm25", "bm25_rrf"]
UNAVAILABLE = "upstream_unavailable: all search targets failed"
INVALID = "invalid_query: query syntax not supported"
INDEX_MARKER = "PRIVATE_INDEX_MARKER_c41e"
COLUMN_MARKER = "undeclared_column_marker_5d2a"
QUERY = "retention"

STATUSES = {"completed", "skipped", "failed"}
REASONS = {
    "index_missing",
    "source_missing",
    "metadata_unavailable",
    "preview_unresolvable",
    "timeout",
    "deadline",
    "upstream_error",
    "uncitable_record",
}
NEXTS = {"query_table", "narrow_scope", "retry_later"}
SKIP_REASONS = {
    "index_missing",
    "source_missing",
    "metadata_unavailable",
    "preview_unresolvable",
}


@pytest.fixture(autouse=True)
def _frozen(monkeypatch) -> None:
    freeze_retrieved_at(monkeypatch)


@pytest.fixture(autouse=True)
def _instant_retry_backoff(monkeypatch) -> None:
    """The 502/503 retry still happens; only its 0.25-0.5 s back-off is
    skipped so the 503 scenarios do not slow the suite."""
    from types import SimpleNamespace

    from mcp_zeeker.core import datasette_client

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(datasette_client, "asyncio", SimpleNamespace(sleep=no_sleep))


@pytest.fixture(params=RANKINGS)
def ranking(request, monkeypatch) -> str:
    monkeypatch.setattr(config, "SEARCH_RANKING", request.param)
    return request.param


@pytest.fixture(params=RANKED)
def ranked(request, monkeypatch) -> str:
    monkeypatch.setattr(config, "SEARCH_RANKING", request.param)
    return request.param


async def _search(env, **arguments):
    return await env.client.call_tool("search", {"query": QUERY, **arguments})


async def _error(env, **arguments) -> str:
    result = await env.client.call_tool(
        "search", {"query": QUERY, **arguments}, raise_on_error=False
    )
    assert result.is_error, "expected an MCP error, got a successful response"
    assert result.structured_content is None
    assert len(result.content) == 1
    return result.content[0].text


def _plan(**kwargs):
    return build_search_plan(
        config.CATALOG,
        databases=kwargs.get("databases"),
        collections=kwargs.get("collections"),
        allowed_databases=config.ALLOWED_DATABASES,
        passages=config.SEARCH_RANKING != "legacy",
        max_targets=config.SEARCH_MAX_PLAN_TARGETS,
        denylist=config.SEARCH_DENYLIST_PATTERNS,
    )


def _targets(coverage: dict) -> dict[tuple[str, str], dict]:
    return {(t["table"], t["channel"]): t for t in coverage["targets"]}


def _check_block(result, **scope) -> dict:
    """The invariants every coverage block satisfies; returns the block."""
    body = result.structured_content
    assert set(body) == {"data", "provenance", "pagination"}
    assert json.loads(result.content[0].text) == body, "text block mirrors the structure"
    pagination = body["pagination"]
    coverage = pagination["coverage"]
    assert set(coverage) == {
        "version",
        "revision",
        "collections",
        "channels",
        "query_status",
        "limited",
        "targets",
    }
    plan = _plan(**scope)
    assert coverage["version"] == 1
    assert coverage["revision"] == config.CATALOG_REVISION
    assert coverage["collections"] == list(plan.collections)
    assert coverage["channels"] == [c.value for c in plan.channels]
    assert isinstance(coverage["limited"], bool)
    # Exactly one outcome per planned target, in plan order, each tuple once.
    assert [(t["collection"], t["table"], t["channel"]) for t in coverage["targets"]] == [
        (t.collection, t.table, t.channel.value) for t in plan.targets
    ]
    completed = []
    for entry in coverage["targets"]:
        assert entry["status"] in STATUSES
        if entry["status"] == "completed":
            assert set(entry) == {"collection", "table", "channel", "status", "hits"}
            assert entry["hits"] is None or (isinstance(entry["hits"], int) and entry["hits"] >= 0)
            completed.append(entry)
        else:
            # A gap has a reason and a next action and is never a zero.
            assert set(entry) == {"collection", "table", "channel", "status", "reason", "next"}
            assert entry["reason"] in REASONS and entry["next"] in NEXTS
            assert (entry["reason"] in SKIP_REASONS) == (entry["status"] == "skipped")
    gaps = len(coverage["targets"]) - len(completed)
    assert completed, "a successful response has at least one completed target"
    assert coverage["query_status"] == ("partial" if gaps else "complete")
    # Counter parity with the legacy fields.
    assert pagination["failed_tables"] == gaps
    known = [e["hits"] for e in completed if e["hits"] is not None]
    assert sorted(pagination["upstream_total_hits"].values()) == sorted(known)
    # Passage totals are never added to their parent's record total.
    for key in pagination["upstream_total_hits"]:
        database, _, table = key.partition(".")
        assert database in plan.databases
        assert config.CATALOG.table(database, table) is not None, "a publicly named table"
    return coverage


# ---------------------------------------------------------------------------
# When the block is present, and that legacy responses do not change shape
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "arguments",
    [{}, {"databases": ["pdpc"]}, {"include_coverage": False}, {"databases": []}],
    ids=["default", "database", "explicit-false", "empty-databases"],
)
async def test_legacy_responses_have_no_coverage_key(ranking, arguments) -> None:
    """Omitted entirely — not null — in the structured content AND the text block."""
    async with catalog_env() as env:
        result = await _search(env, **arguments)
    assert "coverage" not in result.structured_content["pagination"]
    assert '"coverage"' not in result.content[0].text
    assert set(result.structured_content["pagination"]) == {
        "total",
        "next_offset",
        "next_cursor",
        "truncated",
        "upstream_total_hits",
        "failed_tables",
    }


@pytest.mark.parametrize("flag", [None, False, True])
async def test_collection_search_always_reports_coverage(ranking, flag) -> None:
    """Collection selection always requests coverage, even with an explicit false."""
    arguments = {"collections": ["guidance", "enforcement"]}
    if flag is not None:
        arguments["include_coverage"] = flag
    async with catalog_env() as env:
        result = await _search(env, **arguments)
    coverage = _check_block(result, collections=["guidance", "enforcement"])
    assert coverage["query_status"] == "complete"
    assert coverage["collections"] == ["enforcement", "guidance"]
    assert coverage["channels"] == (["record"] if ranking == "legacy" else ["record", "passage"])


@pytest.mark.parametrize(
    "scope", [{}, {"databases": ["pdpc"]}, {"databases": ["sg-gov-newsrooms", "sg-parliament"]}]
)
async def test_include_coverage_adds_the_block_and_nothing_else(ranking, scope) -> None:
    """Counter parity: with include_coverage=true an existing search returns
    the legacy response plus `pagination.coverage` and the EVID-1 row labels —
    same rows otherwise, same counters, no extra upstream request."""
    from mcp_zeeker.core.evidence import LABEL_KEYS

    async with catalog_env() as env:
        legacy = await _search(env, **scope)
        seen = sorted(env.upstream.dispatched())
        env.upstream.reset_records()
        covered = await _search(env, include_coverage=True, **scope)
        assert sorted(env.upstream.dispatched()) == seen, "coverage costs no upstream request"
    _check_block(covered, **scope)
    stripped = json.loads(json.dumps(covered.structured_content))
    del stripped["pagination"]["coverage"]
    assert stripped["data"], "the scenario must serve rows"
    for row in stripped["data"]:
        assert set(LABEL_KEYS) <= set(row)
        for key in LABEL_KEYS:
            del row[key]
    assert stripped == legacy.structured_content


async def test_include_coverage_is_a_strict_boolean() -> None:
    async with catalog_env() as env:
        tools = {t.name: t for t in await env.client.list_tools()}
        prop = tools["search"].input_schema["properties"]["include_coverage"]
        assert prop["type"] == "boolean" and prop["default"] is False
        assert tools["search"].input_schema["required"] == ["query"]
        result = await env.client.call_tool(
            "search", {"query": QUERY, "include_coverage": "yes please"}, raise_on_error=False
        )
        assert result.is_error
        assert env.upstream.seen == []


# ---------------------------------------------------------------------------
# Row 05 — successful zero
# ---------------------------------------------------------------------------


async def test_successful_zero_is_complete(ranking) -> None:
    """Every target ran and matched nothing: `complete`, each target reports
    hits 0, and the empty list means "no matches within this scope"."""
    upstream = CatalogUpstream(rows=0)
    async with catalog_env(upstream) as env:
        result = await _search(env, collections=["guidance", "enforcement"])
    coverage = _check_block(result, collections=["guidance", "enforcement"])
    assert result.structured_content["data"] == []
    assert coverage["query_status"] == "complete"
    assert coverage["limited"] is False
    assert all(t["status"] == "completed" and t["hits"] == 0 for t in coverage["targets"])
    pagination = result.structured_content["pagination"]
    assert pagination["failed_tables"] == 0
    assert set(pagination["upstream_total_hits"].values()) == {0}


# ---------------------------------------------------------------------------
# Row 05 — one missing index (the PRD's worked example)
# ---------------------------------------------------------------------------


async def test_prd_worked_example_is_reproduced_exactly(monkeypatch) -> None:
    """Record-only search of guidance with one missing index: "No matches in
    topic guidance. Regulatory guidance could not be searched. Check that
    table directly." — the block below is the PRD's, verbatim."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "legacy")
    monkeypatch.setattr(
        config, "CATALOG", dataclasses.replace(config.CATALOG, revision="example-1")
    )
    upstream = CatalogUpstream()
    upstream.set_hits("pdpc", "guidance_by_topic", rows=0)
    upstream.drop_index("pdpc", "regulatory_guidance")
    async with catalog_env(upstream) as env:
        result = await _search(env, collections=["guidance"])
    prd = json.loads(
        """
        {
          "version": 1,
          "revision": "example-1",
          "collections": ["guidance"],
          "channels": ["record"],
          "query_status": "partial",
          "limited": false,
          "targets": [
            {"collection":"guidance","table":"guidance_by_topic","channel":"record","status":"completed","hits":0},
            {"collection":"guidance","table":"regulatory_guidance","channel":"record","status":"skipped","reason":"index_missing","next":"query_table"}
          ]
        }
        """
    )
    pagination = result.structured_content["pagination"]
    assert pagination["coverage"] == prd
    # Key order on the wire is the PRD's too.
    wire = json.loads(result.content[0].text)["pagination"]["coverage"]
    assert list(wire) == list(prd)
    assert [list(t) for t in wire["targets"]] == [list(t) for t in prd["targets"]]
    assert result.structured_content["data"] == []
    assert pagination["failed_tables"] == 1
    assert pagination["upstream_total_hits"] == {"pdpc.guidance_by_topic": 0}
    assert ("pdpc", "regulatory_guidance", RECORD) not in env.upstream.dispatched()


async def test_one_missing_index_is_partial_and_keeps_usable_results(ranking) -> None:
    upstream = CatalogUpstream()
    upstream.drop_index("pdpc", "regulatory_guidance")
    async with catalog_env(upstream) as env:
        result = await _search(env, collections=["guidance", "enforcement"], limit=50)
        legacy = await _search(env, databases=["pdpc"], limit=50)
    coverage = _check_block(result, collections=["guidance", "enforcement"])
    assert coverage["query_status"] == "partial"
    gap = _targets(coverage)[("regulatory_guidance", "record")]
    assert gap == {
        "collection": "guidance",
        "table": "regulatory_guidance",
        "channel": "record",
        "status": "skipped",
        "reason": "index_missing",
        "next": "query_table",
    }
    assert {r["table"] for r in result.structured_content["data"]} >= {"guidance_by_topic"}
    # A legacy call sees the same gap through the widened failed_tables.
    assert legacy.structured_content["pagination"]["failed_tables"] == 1
    assert (
        "pdpc.regulatory_guidance"
        not in legacy.structured_content["pagination"]["upstream_total_hits"]
    )


# ---------------------------------------------------------------------------
# A blocked channel is a reported gap, never a silent zero
# ---------------------------------------------------------------------------

BLOCKERS = {
    "undeclared-column": lambda up, db, t: up.widen_index(db, t, COLUMN_MARKER),
    "sidecar-missing": lambda up, db, t: up.drop_sidecar(db, t),
    "no-index": lambda up, db, t: up.drop_index(db, t),
}


@pytest.mark.parametrize("blocker", list(BLOCKERS))
async def test_blocked_record_channel_is_not_a_false_complete_zero(ranking, blocker) -> None:
    """sg-parliament has one searchable table. With its record channel
    blocked nothing can run: the advertised search fails explicitly — never
    `data: []` with `failed_tables: 0`."""
    upstream = CatalogUpstream()
    upstream.rename_index("sg-parliament", "hansard_reports", INDEX_MARKER)
    BLOCKERS[blocker](upstream, "sg-parliament", "hansard_reports")
    async with catalog_env(upstream) as env:
        for scope in ({"databases": ["sg-parliament"]}, {"collections": ["hansard"]}):
            text = await _error(env, **scope)
            assert text == UNAVAILABLE
            assert INDEX_MARKER not in text and COLUMN_MARKER not in text
        assert env.upstream.dispatched() == []
        # With another database in scope the gap is reported and counted.
        result = await _search(env, databases=["sg-parliament", "pdpc"], include_coverage=True)
    coverage = _check_block(result, databases=["sg-parliament", "pdpc"])
    gap = _targets(coverage)[("hansard_reports", "record")]
    assert (gap["status"], gap["reason"]) == ("skipped", "index_missing")
    assert gap["next"] == "query_table"
    assert result.structured_content["pagination"]["failed_tables"] == 1
    wire = result.content[0].text
    assert INDEX_MARKER not in wire and COLUMN_MARKER not in wire


@pytest.mark.parametrize("blocker", list(BLOCKERS))
async def test_blocked_passage_channel_is_reported(ranked, blocker) -> None:
    """A blocked passage channel is a skipped target named by its PUBLIC
    parent — the fragment table and its index never appear in coverage."""
    upstream = CatalogUpstream()
    upstream.rename_index("pdpc", "enforcement_decisions_fragments", INDEX_MARKER)
    BLOCKERS[blocker](upstream, "pdpc", "enforcement_decisions_fragments")
    async with catalog_env(upstream) as env:
        result = await _search(env, collections=["enforcement"])
        legacy = await _search(env, databases=["pdpc"])
    coverage = _check_block(result, collections=["enforcement"])
    assert coverage["query_status"] == "partial"
    targets = _targets(coverage)
    assert targets[("enforcement_decisions", "record")]["status"] == "completed"
    gap = targets[("enforcement_decisions", "passage")]
    assert (gap["status"], gap["reason"], gap["next"]) == (
        "skipped",
        "index_missing",
        "query_table",
    )
    assert ("pdpc", "enforcement_decisions", PASSAGE) not in env.upstream.dispatched()
    assert legacy.structured_content["pagination"]["failed_tables"] == 1
    for response in (result, legacy):
        wire = response.content[0].text
        assert INDEX_MARKER not in wire and COLUMN_MARKER not in wire
    assert "fragments" not in json.dumps(coverage)
    assert "_fts" not in json.dumps(coverage)


async def test_missing_and_hidden_tables_look_the_same(ranking) -> None:
    """A declared table that is absent upstream and one that upstream hides
    are the same public outcome."""
    blocks = []
    for change in ("drop_table", "hide_table"):
        upstream = CatalogUpstream()
        getattr(upstream, change)("pdpc", "regulatory_guidance")
        async with catalog_env(upstream) as env:
            result = await _search(env, collections=["guidance"])
        blocks.append(_check_block(result, collections=["guidance"]))
    assert blocks[0] == blocks[1]
    gap = _targets(blocks[0])[("regulatory_guidance", "record")]
    assert (gap["status"], gap["reason"], gap["next"]) == (
        "skipped",
        "source_missing",
        "retry_later",
    )


async def test_unresolvable_preview_is_a_skip(ranking) -> None:
    upstream = CatalogUpstream()
    upstream.drop_column("pdpc", "regulatory_guidance", "title")
    async with catalog_env(upstream) as env:
        result = await _search(env, collections=["guidance"])
    gap = _targets(_check_block(result, collections=["guidance"]))[
        ("regulatory_guidance", "record")
    ]
    assert gap["status"] == "skipped"
    assert gap["reason"] in {"preview_unresolvable", "index_missing"}
    assert ("pdpc", "regulatory_guidance", RECORD) not in env.upstream.dispatched()


# ---------------------------------------------------------------------------
# Row 05 — failed metadata
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", [503, 500, "timeout"])
@pytest.mark.parametrize("cache", ["cold", "expired"])
async def test_one_database_metadata_failure_is_partial(ranking, mode, cache) -> None:
    """A failed summary for one database skips that database's targets
    (`metadata_unavailable` / `retry_later`); the other databases still run."""
    upstream = CatalogUpstream()
    async with catalog_env(upstream) as env:
        if cache == "expired":
            warm = await _search(env)
            assert warm.structured_content["pagination"]["failed_tables"] == 0
            env.expire_summaries()
            env.upstream.reset_records()
        upstream.fail_summary("sglawwatch", mode)
        legacy = await _search(env)
        covered = await _search(env, include_coverage=True)
    for result in (legacy, covered):
        pagination = result.structured_content["pagination"]
        planned_sglawwatch = [t for t in _plan().targets if t.database == "sglawwatch"]
        assert pagination["failed_tables"] == len(planned_sglawwatch)
        assert not any(k.startswith("sglawwatch.") for k in pagination["upstream_total_hits"])
        rows = result.structured_content["data"]
        assert rows and "sglawwatch" not in {r["database"] for r in rows}
        assert UPSTREAM_ERROR_MARKER not in result.content[0].text
        assert "retry exhausted" not in result.content[0].text
    coverage = _check_block(covered)
    assert coverage["query_status"] == "partial"
    for entry in coverage["targets"]:
        if entry["collection"] in ("commentary", "headlines"):
            assert (entry["status"], entry["reason"], entry["next"]) == (
                "skipped",
                "metadata_unavailable",
                "retry_later",
            )
        else:
            assert entry["status"] == "completed"
    assert not any(db == "sglawwatch" for db, _, _ in env.upstream.dispatched())


@pytest.mark.parametrize("cache", ["cold", "expired"])
async def test_all_metadata_failed_is_upstream_unavailable(ranking, cache) -> None:
    upstream = CatalogUpstream()
    async with catalog_env(upstream) as env:
        if cache == "expired":
            await _search(env)
            env.expire_summaries()
            env.upstream.reset_records()
        for db in config.SEARCH_DEFAULT_DATABASES:
            upstream.fail_summary(db, 503)
        text = await _error(env)
        assert env.upstream.dispatched() == []
    assert text == UNAVAILABLE


# ---------------------------------------------------------------------------
# Row 05 — passage timeout (and other failed requests)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["timeout", "sql_interrupted"])
async def test_passage_timeout_is_a_failed_target(ranked, mode) -> None:
    """A runtime failure of an enabled passage channel appears in the plan."""
    upstream = CatalogUpstream()
    upstream.fail("pdpc", "enforcement_decisions", PASSAGE, mode)
    async with catalog_env(upstream) as env:
        result = await _search(env, collections=["enforcement"])
    coverage = _check_block(result, collections=["enforcement"])
    assert coverage["query_status"] == "partial"
    targets = _targets(coverage)
    assert targets[("enforcement_decisions", "passage")] == {
        "collection": "enforcement",
        "table": "enforcement_decisions",
        "channel": "passage",
        "status": "failed",
        "reason": "timeout",
        "next": "retry_later",
    }
    assert targets[("enforcement_decisions", "record")]["status"] == "completed"
    pagination = result.structured_content["pagination"]
    assert pagination["failed_tables"] == 1
    assert pagination["upstream_total_hits"] == {"pdpc.enforcement_decisions": 2}
    assert result.structured_content["data"], "usable results are kept"


async def test_a_timed_out_zero_is_never_complete(ranking, monkeypatch) -> None:
    """A target still running when the search budget ends is `failed` /
    `deadline` — not a completed zero, even when every other target is empty."""
    monkeypatch.setattr(config, "SEARCH_FAN_OUT_TIMEOUT_S", 0.05)
    upstream = CatalogUpstream(rows=0)
    upstream.fail("pdpc", "regulatory_guidance", RECORD, "hang")
    async with catalog_env(upstream) as env:
        result = await _search(env, collections=["guidance"])
        assert env.limiter.in_flight_total == 0
    coverage = _check_block(result, collections=["guidance"])
    assert result.structured_content["data"] == []
    assert coverage["query_status"] == "partial"
    targets = _targets(coverage)
    assert targets[("guidance_by_topic", "record")] == {
        "collection": "guidance",
        "table": "guidance_by_topic",
        "channel": "record",
        "status": "completed",
        "hits": 0,
    }
    gap = targets[("regulatory_guidance", "record")]
    assert (gap["status"], gap["reason"], gap["next"]) == ("failed", "deadline", "narrow_scope")
    assert "hits" not in gap
    assert result.structured_content["pagination"]["failed_tables"] == 1
    assert (
        "pdpc.regulatory_guidance"
        not in result.structured_content["pagination"]["upstream_total_hits"]
    )


@pytest.mark.parametrize("status", [500, 503, 504, 403, 404])
async def test_upstream_error_is_a_failed_target_without_upstream_text(ranking, status) -> None:
    upstream = CatalogUpstream()
    upstream.fail("pdpc", "guidance_by_topic", RECORD, status)
    async with catalog_env(upstream) as env:
        result = await _search(env, collections=["guidance"])
    coverage = _check_block(result, collections=["guidance"])
    gap = _targets(coverage)[("guidance_by_topic", "record")]
    assert (gap["status"], gap["reason"], gap["next"]) == (
        "failed",
        "upstream_error",
        "retry_later",
    )
    assert UPSTREAM_ERROR_MARKER not in result.content[0].text
    assert str(status) not in json.dumps(coverage)


async def test_uncitable_record_fails_its_target(ranking) -> None:
    """An invalid source record (no source locator) fails the target."""
    upstream = CatalogUpstream()
    row = {c: f"v {c}" for c in upstream._columns("pdpc", "guidance_by_topic")}
    row["page_url"] = None
    upstream.set_rows("pdpc", "guidance_by_topic", RECORD, [row])
    async with catalog_env(upstream) as env:
        result = await _search(env, collections=["guidance"])
    gap = _targets(_check_block(result, collections=["guidance"]))[("guidance_by_topic", "record")]
    assert (gap["status"], gap["reason"], gap["next"]) == (
        "failed",
        "uncitable_record",
        "retry_later",
    )
    assert "guidance_by_topic" not in {r["table"] for r in result.structured_content["data"]}


# ---------------------------------------------------------------------------
# Row 05 — all unavailable: an error with a request ID, never an empty list
# ---------------------------------------------------------------------------


def _all(upstream: CatalogUpstream, plan, mode) -> None:
    for target in plan.targets:
        upstream.fail(target.database, target.table, target.channel.value, mode)


@pytest.mark.parametrize("mode", [500, 503, "timeout", "sql_interrupted"])
@pytest.mark.parametrize(
    "scope",
    [{}, {"databases": ["pdpc"]}, {"collections": ["guidance"]}, {"include_coverage": True}],
    ids=["default", "database", "collection", "coverage-flag"],
)
async def test_nothing_completed_is_upstream_unavailable(ranking, mode, scope) -> None:
    """No target completed: `upstream_unavailable`, never a successful empty
    list — and a timeout is never promoted to `invalid_query`."""
    upstream = CatalogUpstream()
    selector = {k: v for k, v in scope.items() if k != "include_coverage"}
    _all(upstream, _plan(**selector), mode)
    async with catalog_env(upstream) as env:
        text = await _error(env, **scope)
        assert env.limiter.in_flight_total == 0 and env.limiter.queued_total == 0
    assert text == UNAVAILABLE
    assert UPSTREAM_ERROR_MARKER not in text and QUERY not in text


async def test_budget_expiry_of_every_target_is_upstream_unavailable(ranking, monkeypatch) -> None:
    monkeypatch.setattr(config, "SEARCH_FAN_OUT_TIMEOUT_S", 0.05)
    upstream = CatalogUpstream()
    _all(upstream, _plan(collections=["guidance"]), "hang")
    async with catalog_env(upstream) as env:
        text = await _error(env, collections=["guidance"])
        assert env.limiter.in_flight_total == 0
    assert text == UNAVAILABLE
    assert upstream.in_flight == 0, "cancelled requests were drained"


async def test_empty_executable_plan_is_upstream_unavailable(ranking) -> None:
    """An advertised search in which nothing can be dispatched."""
    upstream = CatalogUpstream()
    upstream.drop_index("pdpc", "guidance_by_topic")
    upstream.drop_table("pdpc", "regulatory_guidance")
    async with catalog_env(upstream) as env:
        text = await _error(env, collections=["guidance"])
        assert env.upstream.dispatched() == []
    assert text == UNAVAILABLE


async def test_unavailable_error_carries_the_request_id(ranking) -> None:
    upstream = CatalogUpstream()
    _all(upstream, _plan(collections=["guidance"]), 500)
    structlog.contextvars.bind_contextvars(request_id="rid-coverage-1")
    try:
        async with catalog_env(upstream) as env:
            unavailable = await _error(env, collections=["guidance"])
            upstream2 = env.upstream
            _all(upstream2, _plan(collections=["guidance"]), 400)
            invalid = await _error(env, collections=["guidance"])
    finally:
        structlog.contextvars.unbind_contextvars("request_id")
    assert unavailable == f"{UNAVAILABLE} [request_id: rid-coverage-1]"
    assert invalid == f"{INVALID} [request_id: rid-coverage-1]"


# ---------------------------------------------------------------------------
# Row 05 — malformed query
# ---------------------------------------------------------------------------


async def test_all_400_keeps_invalid_query(ranking) -> None:
    upstream = CatalogUpstream()
    _all(upstream, _plan(collections=["guidance", "enforcement"]), 400)
    async with catalog_env(upstream) as env:
        text = await _error(env, collections=["guidance", "enforcement"])
        legacy = await _error(env, databases=["pdpc"])
    assert text == INVALID and legacy == INVALID


async def test_all_dispatched_400_with_a_skipped_target_is_still_invalid_query(ranking) -> None:
    """The skipped target was never asked, so it says nothing about the query."""
    upstream = CatalogUpstream()
    _all(upstream, _plan(collections=["guidance"]), 400)
    upstream.drop_index("pdpc", "regulatory_guidance")
    async with catalog_env(upstream) as env:
        text = await _error(env, collections=["guidance"])
    assert text == INVALID


@pytest.mark.parametrize("other", ["timeout", "sql_interrupted", 500, "hang"])
async def test_400_mixed_with_another_failure_is_not_invalid_query(
    ranking, other, monkeypatch
) -> None:
    monkeypatch.setattr(config, "SEARCH_FAN_OUT_TIMEOUT_S", 0.05)
    upstream = CatalogUpstream()
    upstream.fail("pdpc", "guidance_by_topic", RECORD, 400)
    upstream.fail("pdpc", "regulatory_guidance", RECORD, other)
    async with catalog_env(upstream) as env:
        text = await _error(env, collections=["guidance"])
    assert text == UNAVAILABLE


async def test_a_400_beside_a_completed_target_is_a_partial_response(ranking) -> None:
    upstream = CatalogUpstream()
    upstream.fail("pdpc", "guidance_by_topic", RECORD, 400)
    async with catalog_env(upstream) as env:
        result = await _search(env, collections=["guidance"])
    coverage = _check_block(result, collections=["guidance"])
    assert coverage["query_status"] == "partial"
    assert _targets(coverage)[("guidance_by_topic", "record")]["reason"] == "upstream_error"


async def test_scope_and_empty_query_errors_are_unchanged() -> None:
    async with catalog_env() as env:
        blank = await env.client.call_tool(
            "search", {"query": " ", "include_coverage": True}, raise_on_error=False
        )
        assert blank.content[0].text == INVALID
        assert env.upstream.seen == []


# ---------------------------------------------------------------------------
# Row 05 — clipped top-k and the `limited` flag
# ---------------------------------------------------------------------------


async def test_ranking_clip_sets_limited(ranking) -> None:
    upstream = CatalogUpstream(rows=3)
    async with catalog_env(upstream) as env:
        clipped = await _search(env, collections=["guidance"], limit=1)
        whole = await _search(env, collections=["guidance"], limit=50)
    assert len(clipped.structured_content["data"]) == 1
    assert _check_block(clipped, collections=["guidance"])["limited"] is True
    assert len(whole.structured_content["data"]) == 6
    assert _check_block(whole, collections=["guidance"])["limited"] is False
    # Per-target totals are exposed where known.
    assert clipped.structured_content["pagination"]["upstream_total_hits"] == {
        "pdpc.guidance_by_topic": 3,
        "pdpc.regulatory_guidance": 3,
    }


async def test_more_matches_than_fetched_sets_limited(ranking) -> None:
    upstream = CatalogUpstream()
    upstream.set_hits("pdpc", "guidance_by_topic", rows=2, total=45)
    async with catalog_env(upstream) as env:
        result = await _search(env, collections=["guidance"], limit=50)
    coverage = _check_block(result, collections=["guidance"])
    assert coverage["limited"] is True
    assert _targets(coverage)[("guidance_by_topic", "record")]["hits"] == 45


async def test_capped_upstream_response_sets_limited(ranking) -> None:
    upstream = CatalogUpstream()
    upstream.set_hits("pdpc", "guidance_by_topic", rows=2, truncated=True)
    async with catalog_env(upstream) as env:
        result = await _search(env, collections=["guidance"], limit=50)
    assert _check_block(result, collections=["guidance"])["limited"] is True


async def test_unknown_total_is_null_and_limited_never_zero(monkeypatch) -> None:
    """Datasette reports no count when its own count times out. The target
    completed, but its total is unknown: hits is null, the legacy map has no
    entry for it (never a false 0), and `limited` is true."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "legacy")
    upstream = CatalogUpstream()
    upstream.set_hits("pdpc", "guidance_by_topic", rows=2, unknown_total=True)
    async with catalog_env(upstream) as env:
        result = await _search(env, collections=["guidance"], limit=50)
        legacy = await _search(env, databases=["pdpc"], limit=50)
    coverage = _check_block(result, collections=["guidance"])
    entry = _targets(coverage)[("guidance_by_topic", "record")]
    assert entry == {
        "collection": "guidance",
        "table": "guidance_by_topic",
        "channel": "record",
        "status": "completed",
        "hits": None,
    }
    assert coverage["limited"] is True
    assert coverage["query_status"] == "complete"
    for response in (result, legacy):
        pagination = response.structured_content["pagination"]
        assert "pdpc.guidance_by_topic" not in pagination["upstream_total_hits"]
        assert pagination["failed_tables"] == 0
        assert {r["table"] for r in response.structured_content["data"]} >= {"guidance_by_topic"}


async def test_passage_and_record_totals_are_reported_separately(ranked) -> None:
    """Do not sum passage and parent counts into a count of decisions."""
    upstream = CatalogUpstream()
    upstream.set_hits("pdpc", "enforcement_decisions", RECORD, rows=2, total=7)
    upstream.set_hits("pdpc", "enforcement_decisions", PASSAGE, rows=2, total=11)
    async with catalog_env(upstream) as env:
        result = await _search(env, collections=["enforcement"])
    coverage = _check_block(result, collections=["enforcement"])
    targets = _targets(coverage)
    assert targets[("enforcement_decisions", "record")]["hits"] == 7
    assert targets[("enforcement_decisions", "passage")]["hits"] == 11
    assert result.structured_content["pagination"]["upstream_total_hits"] == {
        "pdpc.enforcement_decisions": 7,
        "pdpc.enforcement_decisions_fragments": 11,
    }
    assert 18 not in [t.get("hits") for t in coverage["targets"]]


# ---------------------------------------------------------------------------
# No private name and no upstream text in any coverage block or error
# ---------------------------------------------------------------------------


async def test_private_index_names_and_upstream_text_never_surface(ranking) -> None:
    upstream = CatalogUpstream()
    plan = _plan(collections=["guidance", "enforcement", "hansard", "newsrooms"])
    for i, target in enumerate(plan.targets):
        table = target.table if target.channel.value == "record" else f"{target.table}_fragments"
        upstream.rename_index(target.database, table, f"{INDEX_MARKER}_{i}")
    upstream.fail("pdpc", "guidance_by_topic", RECORD, 500)
    upstream.widen_index("pdpc", "regulatory_guidance", COLUMN_MARKER)
    upstream.fail("sg-gov-newsrooms", "acra_news", RECORD, "timeout")
    upstream.fail_summary("sg-parliament", 500)
    scope = {"collections": ["guidance", "enforcement", "hansard", "newsrooms"]}
    async with catalog_env(upstream) as env:
        result = await _search(env, limit=100, **scope)
    coverage = _check_block(result, **scope)
    assert coverage["query_status"] == "partial"
    assert {t["reason"] for t in coverage["targets"] if "reason" in t} == {
        "upstream_error",
        "index_missing",
        "timeout",
        "metadata_unavailable",
    }
    wire = result.content[0].text
    for forbidden in (INDEX_MARKER, COLUMN_MARKER, UPSTREAM_ERROR_MARKER, "_fts", "fake upstream"):
        assert forbidden not in json.dumps(coverage)
        assert forbidden not in wire
    assert "fragments" not in json.dumps(coverage)


# ---------------------------------------------------------------------------
# Property: random plans and failures
# ---------------------------------------------------------------------------

_SEARCHABLE = [
    "judgments",
    "case-notes",
    "commentary",
    "headlines",
    "enforcement",
    "guidance",
    "newsrooms",
    "hansard",
]
_TARGET_FATES = ["ok", "ok", "ok", "zero", "many", 500, 400, "timeout", "sql_interrupted", "hang"]
_SKIPS = ["drop_index", "drop_table", "hide_table", "widen_index"]


def random_scenario(rng: random.Random):
    """A random scope and a random fate for every planned target."""
    scope: dict
    kind = rng.choice(["collections", "collections", "databases", "default"])
    if kind == "collections":
        scope = {"collections": rng.sample(_SEARCHABLE, rng.randint(1, 4))}
    elif kind == "databases":
        scope = {
            "databases": rng.sample(list(config.ALLOWED_DATABASES), rng.randint(1, 3)),
            "include_coverage": True,
        }
    else:
        scope = {"include_coverage": True}
    selector = {k: v for k, v in scope.items() if k != "include_coverage"}
    plan = _plan(**selector)
    upstream = CatalogUpstream()
    expected: dict[tuple[str, str, str], str] = {}
    bad_databases = {db for db in plan.databases if rng.random() < 0.12}
    for db in bad_databases:
        upstream.fail_summary(db, rng.choice([500, 503, "timeout"]))
    skipped_tables: set[tuple[str, str]] = set()
    for target in plan.targets:
        key = (target.database, target.table, target.channel.value)
        if target.database in bad_databases:
            expected[key] = "skipped"
            continue
        if (target.database, target.table) in skipped_tables:
            expected[key] = "skipped"
            continue
        if target.channel.value == "record" and rng.random() < 0.15:
            change = rng.choice(_SKIPS)
            if change == "widen_index":
                upstream.widen_index(target.database, target.table, COLUMN_MARKER)
            else:
                getattr(upstream, change)(target.database, target.table)
            expected[key] = "skipped"
            if change in ("drop_table", "hide_table"):
                skipped_tables.add((target.database, target.table))  # its passage too
            continue
        fate = rng.choice(_TARGET_FATES)
        if fate == "ok":
            expected[key] = "completed"
        elif fate == "zero":
            upstream.set_hits(*key, rows=0)
            expected[key] = "completed"
        elif fate == "many":
            upstream.set_hits(*key, rows=3, total=rng.randint(3, 500))
            expected[key] = "completed"
        else:
            upstream.fail(*key, fate)
            expected[key] = "failed"
    return scope, selector, plan, upstream, expected


# Fan-out budget of the random property, and of its one replay.
_BUDGET_S = 0.05
_REPLAY_BUDGET_S = 2.0
# What each injected failure mode is expected to end as, once dispatched.
_ANSWERED = ("completed", "upstream_error", "timeout", "uncitable_record")


class DeadlineMiss(Exception):  # noqa: N818 — an outcome, not a defect
    """The ONLY mismatch the timing replay forgives: targets that should have
    answered (completed, or failed with an answer) ran out of the real-time
    fan-out budget and ended failed/deadline, and nothing else differs.

    Deliberately NOT an AssertionError, so no other failed check can ever be
    mistaken for it. Raised by `check_random_scenario` only after every other
    assertion has run and passed on the same response."""


def _dispatched_reason(mode: int | str) -> str:
    """The public reason a dispatched target fails with, by fault mode."""
    if mode == "hang":
        return "deadline"
    if mode in ("timeout", "sql_interrupted"):
        return "timeout"
    return "upstream_error"


def _logged_table(key: tuple[str, str, str]) -> tuple[str, str]:
    """The (database, table) a target's `search_table_failed` event names: the
    table for a record target, the fragment table for a passage target."""
    db, table, channel = key
    if channel == PASSAGE:
        decl = config.CATALOG.table(db, table)
        assert decl is not None and decl.passage_search is not None, key
        return db, decl.passage_search.fragment_table
    return db, table


def _logged_reason(error_class: str) -> str:
    """The public reason of a logged failure class (core/search `_failure_reason`)."""
    if error_class == "UncitableRecord":
        return "uncitable_record"
    if error_class == "QueryTimeoutError":
        return "timeout"
    return "upstream_error"


async def check_random_scenario(seed: int, *, prepare=None, settle_s: float = 0.0) -> str:
    """Run one random scenario and assert the SRCH-2 invariants. Returns how
    the call ended ("complete" / "partial" / "unavailable" / "invalid").

    Invariant (R16): every check runs on every attempt and fails at once —
    drain, hidden-field markers, response shape, coverage/counter parity,
    the outcome class (status and, for a dispatched failure, its reason) and
    hits of every planned target, error text. The single exception is a
    real-time deadline miss, identified positively: the only difference from
    the expectation is that targets which should have answered ended
    failed/deadline (plus what follows arithmetically). That case raises
    `DeadlineMiss`, last.

    `prepare(rng, plan, upstream, expected)` may add faults (and correct
    `expected`) before the call; `settle_s` waits that long after the call
    before the drain checks (a metadata refresh abandoned by the search ends
    at its own ceiling, not with the search)."""
    rng = random.Random(seed)
    scope, selector, plan, upstream, expected = random_scenario(rng)
    limit = rng.choice([1, 5, 20, 100])
    if prepare is not None:
        prepare(rng, plan, upstream, expected)
    async with catalog_env(upstream) as env:
        with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as logs:
            result = await env.client.call_tool(
                "search", {"query": QUERY, "limit": limit, **scope}, raise_on_error=False
            )
        if settle_s:
            await asyncio.sleep(settle_s)
        if env.limiter.in_flight_total or env.limiter.queued_total:
            # pytest.fail, not assert: a leak is never forgiven by the replay below.
            pytest.fail(f"limiter not drained (seed {seed})")
        admission = env.limiter.search_admission
        if (admission.in_use, admission.waiting) != (0, 0):
            pytest.fail(f"search admission not drained (seed {seed})")
    if upstream.in_flight:
        pytest.fail(f"upstream requests not drained (seed {seed})")
    text = result.content[0].text
    for forbidden in (COLUMN_MARKER, UPSTREAM_ERROR_MARKER, "fake upstream", "_fts"):
        assert forbidden not in text, (seed, forbidden)

    # The expected outcome class of every planned target.
    want: dict[tuple[str, str, str], tuple[str, str | None]] = {}
    for key, status in expected.items():
        mode = upstream._fail.get(key) if status == "failed" else None
        want[key] = (status, None if mode is None else _dispatched_reason(mode))
    want_counts = {
        "completed": sum(1 for s, _ in want.values() if s == "completed"),
        "skipped": sum(1 for s, _ in want.values() if s == "skipped"),
        **{r: sum(1 for _, x in want.values() if x == r) for r in REASONS - SKIP_REASONS},
    }

    # The aggregate event agrees with itself and with the plan on every attempt.
    (event,) = [e for e in logs if e.get("event") == "search_outcomes"]
    assert event["planned"] == len(plan.targets), seed
    assert event["completed"] + event["skipped"] + event["failed"] == event["planned"], seed
    assert event["skipped"] + event["failed"] == sum(event[r] for r in REASONS), seed
    assert event["skipped"] == want_counts["skipped"], seed  # decided before dispatch
    assert sum(event[r] for r in SKIP_REASONS) == event["skipped"], seed
    late = event["deadline"] - want_counts["deadline"]
    assert late >= 0, (seed, "fewer deadline outcomes than hung targets")
    # Only answered outcomes may turn into deadlines, and they must account
    # for every extra deadline exactly.
    lost = {k: want_counts[k] - event[k] for k in _ANSWERED}
    assert all(v >= 0 for v in lost.values()), (seed, lost)
    assert sum(lost.values()) == late, (seed, lost, late)
    # Per target, on every attempt (an error response has no coverage block,
    # so the counts alone cannot tell two swapped outcomes apart): a target
    # that answered with a failure logs its class; one that should complete,
    # hang, or was cut off by the budget logs none.
    logged: dict[tuple[str, str], list[str]] = {}
    for e in logs:
        if e.get("event") == "search_table_failed":
            logged.setdefault((e["database"], e["table"]), []).append(e["error_class"])
    for key, (status, reason) in want.items():
        if status == "skipped" or (status == "failed" and reason is None):
            continue
        got = [_logged_reason(c) for c in logged.get(_logged_table(key), [])]
        allowed = ([], [reason]) if reason in _ANSWERED else ([],)
        assert got in allowed, (seed, key, got, (status, reason))

    if result.is_error:
        assert result.structured_content is None, seed
        assert text in (UNAVAILABLE, INVALID), (seed, text)
        assert event["completed"] == 0, seed
        if late:
            # Every target that should have completed ran out of time. A
            # deadline is never an invalid query.
            assert text == UNAVAILABLE, (seed, text)
            raise DeadlineMiss(f"seed {seed}: {late} target(s) missed the budget")
        # None completed → an error, never a successful empty list.
        assert want_counts["completed"] == 0, (seed, text)
        failed_modes = {
            upstream._fail[k] for k, v in expected.items() if v == "failed" and k in upstream._fail
        }
        dispatched_all_400 = bool(failed_modes) and failed_modes == {400}
        assert (text == INVALID) == dispatched_all_400, (seed, text, failed_modes)
        return "invalid" if text == INVALID else "unavailable"

    assert not result.is_error, (seed, text)
    coverage = _check_block(result, **selector)
    entries = {
        (t.database, t.table, t.channel.value): entry
        for t, entry in zip(plan.targets, coverage["targets"], strict=True)
    }
    # The event and the block describe the same outcomes.
    assert event["completed"] == sum(1 for e in entries.values() if e["status"] == "completed")
    for reason in REASONS:
        assert event[reason] == sum(1 for e in entries.values() if e.get("reason") == reason)
    missed = []
    for key, (status, reason) in want.items():
        entry = entries[key]
        got = (entry["status"], None if entry["status"] == "skipped" else entry.get("reason"))
        if got == (status, reason):
            if status == "completed":
                rows, total = upstream._hits.get(key, (upstream.default_rows, None))
                assert entry["hits"] == (rows if total is None else total), (seed, key, entry)
            continue
        is_late = got == ("failed", "deadline") and (status, reason) != ("failed", "deadline")
        assert is_late and status != "skipped", (seed, key, got, (status, reason))
        missed.append(key)
    assert len(missed) == late, (seed, missed, late)
    assert len(result.structured_content["data"]) <= limit
    if missed:
        raise DeadlineMiss(f"seed {seed}: {len(missed)} target(s) missed the budget")
    return coverage["query_status"]


async def run_with_timing_replay(seed: int, monkeypatch) -> str:
    """`check_random_scenario` under the real 50 ms fan-out budget, replayed
    once with a generous budget ONLY on a `DeadlineMiss`. Any other failure —
    an assertion, a leak (pytest.fail) — propagates from the first attempt.
    On the replay everything must hold exactly, deadline included."""
    try:
        return await check_random_scenario(seed)
    except DeadlineMiss:
        # The 50 ms budget is real time: on a loaded machine a healthy target
        # can miss it and end failed/deadline, which is correct behaviour but
        # not what the scenario expects.
        budget = config.SEARCH_FAN_OUT_TIMEOUT_S
        monkeypatch.setattr(config, "SEARCH_FAN_OUT_TIMEOUT_S", _REPLAY_BUDGET_S)
        try:
            return await check_random_scenario(seed)
        except DeadlineMiss as again:
            pytest.fail(f"deadline missed again on the replay: {again}")
        finally:
            monkeypatch.setattr(config, "SEARCH_FAN_OUT_TIMEOUT_S", budget)


@pytest.mark.parametrize("block", range(4))
async def test_random_plans_and_failures_keep_the_invariants(ranking, block, monkeypatch) -> None:
    """Exactly one outcome per planned tuple, of the expected class;
    `failed_tables` equals the non-completed count; `upstream_total_hits`
    only holds completed public targets; `query_status` follows the SRCH-2
    table; a search with no completed target is an error. Only a real-time
    deadline miss is replayed (see `run_with_timing_replay`)."""
    monkeypatch.setattr(config, "SEARCH_FAN_OUT_TIMEOUT_S", _BUDGET_S)
    endings = set()
    for i in range(12):
        seed = RANKINGS.index(ranking) * 1000 + block * 100 + i
        endings.add(await run_with_timing_replay(seed, monkeypatch))
    assert endings <= {"complete", "partial", "unavailable", "invalid"}


def _hang_one_summary(rng, plan, upstream, expected) -> None:
    """Injected deadline fault: one planned database's metadata never
    answers. Discovery gives up on it at its budget; its targets are
    skipped and the rest of the plan runs."""
    database = rng.choice(plan.databases)
    upstream._fail.pop(("summary", database), None)
    upstream.hang_summary(database)
    for target in plan.targets:
        if target.database == database:
            key = (target.database, target.table, target.channel.value)
            upstream._fail.pop(key, None)
            expected[key] = "skipped"


@pytest.mark.parametrize("injected", ["request_deadline", "hung_metadata", "both"])
@pytest.mark.parametrize("block", range(3))
def test_random_plans_keep_the_invariants_when_time_runs_out(
    ranking, block, injected, monkeypatch
) -> None:
    """PERF-1: the same invariants as above, with the budgets left at their
    defaults and time running out for a different reason each time — the
    fan-out budget (a hung target), the request deadline (shorter than the
    fan-out budget), the discovery budget (hung metadata). Exactly one
    outcome per planned tuple, a search with no completed target is an
    error, and every limiter and admission counter drains. Virtual clock:
    the multi-second budgets cost no real time."""
    from tests.perf.virtual_clock import run_virtual

    if injected in ("request_deadline", "both"):
        # Fan-out is cut by the request deadline (less the merge reserve),
        # not by its own 2.0 s budget.
        monkeypatch.setitem(config.TOOL_DEADLINES_S, "search", 0.8)
    prepare = _hang_one_summary if injected in ("hung_metadata", "both") else None
    settle_s = config.DATABASE_SUMMARY_REFRESH_TIMEOUT_S + 0.1 if prepare else 0.0
    endings = set()
    for i in range(10):
        seed = 50_000 + RANKINGS.index(ranking) * 1000 + block * 100 + i
        endings.add(
            run_virtual(lambda s=seed: check_random_scenario(s, prepare=prepare, settle_s=settle_s))
        )
    assert endings <= {"complete", "partial", "unavailable", "invalid"}


# -- the replay itself must be able to fail (R16) ----------------------------
#
# Each proof finds a seed of the right shape, then perturbs the FIRST attempt
# (or every attempt) of `run_with_timing_replay` through a wrapped
# `catalog_env`: a slow target (the real-time miss the replay exists for), a
# leaked marker, a wrong outcome, a leak.


def _seed_with(predicate, start: int) -> int:
    for seed in range(start, start + 2000):
        _scope, _sel, _plan, _up, expected = random_scenario(random.Random(seed))
        if predicate(expected):
            return seed
    raise AssertionError("no seed of that shape")


def _completed(expected) -> list[tuple[str, str, str]]:
    return [k for k, v in expected.items() if v == "completed"]


def _perturb(monkeypatch, *, before=None, after=None, attempts=(0,)) -> list[int]:
    """Wrap this module's `catalog_env`: on the listed attempts, `before(upstream)`
    runs before the call and `after(upstream, result)` after it. Returns the
    attempt log (one entry per `check_random_scenario` run)."""
    real = catalog_env
    log: list[int] = []

    @contextlib.asynccontextmanager
    async def wrapped(upstream=None):
        attempt = len(log)
        log.append(attempt)
        hit = attempt in attempts
        if hit and before is not None:
            before(upstream)
        async with real(upstream) as env:
            if hit and after is not None:
                call = env.client.call_tool

                async def call_tool(*args, **kwargs):
                    result = await call(*args, **kwargs)
                    after(upstream, result)
                    return result

                monkeypatch.setattr(env.client, "call_tool", call_tool)
            yield env

    monkeypatch.setattr(sys.modules[__name__], "catalog_env", wrapped)
    return log


def _slow(keys, seconds: float):
    def before(upstream) -> None:
        for key in keys:
            upstream._slow[key] = seconds

    return before


def _expected(seed: int):
    return random_scenario(random.Random(seed))[4]


@pytest.fixture
def _budget(monkeypatch) -> None:
    monkeypatch.setattr(config, "SEARCH_FAN_OUT_TIMEOUT_S", _BUDGET_S)


def _leak_marker(upstream, result) -> None:
    block = result.content[0]
    result.content[0] = block.model_copy(update={"text": block.text + COLUMN_MARKER})


@pytest.mark.parametrize("shape", ["success", "error"])
async def test_replay_never_forgives_a_marker_in_the_first_response(
    ranking, shape, _budget, monkeypatch
) -> None:
    """(a) The reviewer's mutation: the forbidden column marker in the first
    response only. It fails on that attempt; there is no replay."""
    if shape == "success":
        seed = _seed_with(lambda e: len(_completed(e)) >= 1, 7000)
    else:
        seed = _seed_with(lambda e: not _completed(e), 7000)
    log = _perturb(monkeypatch, after=_leak_marker)
    with pytest.raises(AssertionError, match=COLUMN_MARKER):
        await run_with_timing_replay(seed, monkeypatch)
    assert log == [0], "no replay"


async def test_replay_never_forgives_a_marker_beside_a_deadline_miss(
    ranking, _budget, monkeypatch
) -> None:
    """The deadline is raised last: a real miss on the same response does not
    launder a failed check into a replay."""
    seed = _seed_with(lambda e: len(_completed(e)) >= 2, 7100)
    slow = _slow(_completed(_expected(seed))[:1], 1.0)
    log = _perturb(monkeypatch, before=slow, after=_leak_marker)
    with pytest.raises(AssertionError, match=COLUMN_MARKER):
        await run_with_timing_replay(seed, monkeypatch)
    assert log == [0], "no replay"


@pytest.mark.parametrize("which", ["one", "all"])
async def test_replay_forgives_a_real_deadline_miss_once(
    ranking, which, _budget, monkeypatch
) -> None:
    """(b) A healthy target that misses the real-time budget on the first
    attempt — one of several (a partial response), or every one that should
    have completed (an `upstream_unavailable` error) — is replayed once and
    the replay passes."""
    seed = _seed_with(lambda e: len(_completed(e)) >= 2, 7200)
    keys = _completed(_expected(seed))
    log = _perturb(monkeypatch, before=_slow(keys[:1] if which == "one" else keys, 1.0))
    with pytest.raises(DeadlineMiss):
        await check_random_scenario(seed)
    log.clear()
    assert await run_with_timing_replay(seed, monkeypatch) in {"complete", "partial"}
    assert log == [0, 1], "exactly one replay"
    assert config.SEARCH_FAN_OUT_TIMEOUT_S == _BUDGET_S, "the budget is restored"


@pytest.mark.parametrize("mismatch", [500, "timeout", "hits", "skipped"])
async def test_replay_never_forgives_another_outcome_mismatch(
    ranking, mismatch, _budget, monkeypatch
) -> None:
    """(c) A target that should have completed but failed for another reason
    (an upstream error; a `timeout`, which is not a budget miss), reported
    the wrong hits, or was skipped: fails on the first attempt, no replay."""
    seed = _seed_with(lambda e: len(_completed(e)) >= 2 and _completed(e)[0][2] == RECORD, 7300)
    key = _completed(_expected(seed))[0]

    def before(upstream) -> None:
        if mismatch == "skipped":
            upstream.drop_index(key[0], key[1])
        elif mismatch != "hits":
            upstream.fail(*key, mismatch)

    def after(upstream, _result) -> None:
        # The served total no longer matches what upstream reported.
        upstream._hits[key] = (1, 987)

    log = _perturb(monkeypatch, before=before, after=after if mismatch == "hits" else None)
    with pytest.raises(AssertionError):
        await run_with_timing_replay(seed, monkeypatch)
    assert log == [0], "no replay"


async def test_replay_never_forgives_a_leak(ranking, _budget, monkeypatch) -> None:
    """(d) An upstream request still in flight after the call fails at once."""
    seed = _seed_with(lambda e: len(_completed(e)) >= 1, 7400)

    def leak(upstream, _result) -> None:
        upstream.in_flight += 1

    log = _perturb(monkeypatch, after=leak)
    with pytest.raises(pytest.fail.Exception, match="not drained"):
        await run_with_timing_replay(seed, monkeypatch)
    assert log == [0], "no replay"


async def test_replay_never_forgives_wrong_hits_beside_a_deadline_miss(
    ranking, _budget, monkeypatch
) -> None:
    """(e) Invariant (R16): the per-target checks (outcome and hits of every
    target that did NOT miss the budget, the coverage block) run on the same
    attempt as a real deadline miss, before `DeadlineMiss` is raised. One
    healthy target is slow (a real miss) and another reports the wrong hits:
    the first attempt fails on the hits; there is no replay. (A check that
    raised `DeadlineMiss` as soon as any target was late would replay this
    and pass.)"""
    seed = _seed_with(
        lambda e: sum(1 for k in _completed(e) if k[2] == RECORD) >= 3 and len(_completed(e)) >= 3,
        7500,
    )
    keys = [k for k in _completed(_expected(seed)) if k[2] == RECORD]
    slow_key, wrong_key = keys[0], keys[1]

    def after(upstream, _result) -> None:
        upstream._hits[wrong_key] = (1, 987)

    log = _perturb(monkeypatch, before=_slow([slow_key], 1.0), after=after)
    with pytest.raises(AssertionError):
        await run_with_timing_replay(seed, monkeypatch)
    assert log == [0], "no replay"


async def test_a_deadline_miss_on_the_replay_fails(ranking, _budget, monkeypatch) -> None:
    """(e) A miss that persists with the generous budget is a failure."""
    seed = _seed_with(lambda e: len(_completed(e)) >= 2, 7500)
    keys = _completed(_expected(seed))[:1]
    monkeypatch.setattr(sys.modules[__name__], "_REPLAY_BUDGET_S", 0.2)
    log = _perturb(monkeypatch, before=_slow(keys, 5.0), attempts=(0, 1))
    with pytest.raises(pytest.fail.Exception, match="deadline missed again"):
        await run_with_timing_replay(seed, monkeypatch)
    assert log == [0, 1]


# ---------------------------------------------------------------------------
# Aggregate monitoring event
# ---------------------------------------------------------------------------


def test_search_outcomes_fields_are_locked() -> None:
    assert config.SEARCH_OUTCOMES_FIELDS == (
        "request_id",
        "ip_prefix",
        "tool",
        "planned",
        "completed",
        "skipped",
        "failed",
        "index_missing",
        "source_missing",
        "metadata_unavailable",
        "preview_unresolvable",
        "timeout",
        "deadline",
        "upstream_error",
        "uncitable_record",
    )
    assert set(config.SEARCH_OUTCOMES_FIELDS[7:]) == REASONS


async def test_search_outcomes_event_counts_only(ranking) -> None:
    upstream = CatalogUpstream()
    upstream.drop_index("pdpc", "regulatory_guidance")
    upstream.fail("pdpc", "guidance_by_topic", RECORD, "timeout")
    async with catalog_env(upstream) as env:
        with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as logs:
            await _search(env, collections=["guidance", "enforcement"])
            await _search(env, databases=["pdpc"])
    events = [e for e in logs if e.get("event") == "search_outcomes"]
    assert len(events) == 2, "one event per search, with or without coverage"
    planned = 3 if ranking == "legacy" else 4
    for event in events:
        assert set(event) - {"event", "log_level", "level", "timestamp"} <= set(
            config.SEARCH_OUTCOMES_FIELDS
        )
        assert event["tool"] == "search"
        assert event["planned"] == planned
        assert (event["completed"], event["skipped"], event["failed"]) == (planned - 2, 1, 1)
        assert event["index_missing"] == 1 and event["timeout"] == 1
        assert event["skipped"] + event["failed"] == sum(event[r] for r in REASONS)
        values = [v for k, v in event.items() if k in config.SEARCH_OUTCOMES_FIELDS[3:]]
        assert all(isinstance(v, int) for v in values)
        assert QUERY not in json.dumps(event) and "guidance" not in json.dumps(event)
    # The locked tool_call event gained no field.
    for event in (e for e in logs if e.get("event") == "tool_call"):
        assert set(event) - {"event", "log_level", "level", "timestamp"} <= set(config.LOG_FIELDS)


async def test_search_outcomes_event_is_emitted_when_the_search_fails(ranking) -> None:
    upstream = CatalogUpstream()
    _all(upstream, _plan(collections=["guidance"]), 500)
    async with catalog_env(upstream) as env:
        with capture_logs(processors=[structlog.contextvars.merge_contextvars]) as logs:
            await _error(env, collections=["guidance"])
    (event,) = [e for e in logs if e.get("event") == "search_outcomes"]
    assert (event["planned"], event["completed"], event["failed"]) == (2, 0, 2)
    assert event["upstream_error"] == 2
    assert len([e for e in logs if e.get("event") == "search_timing"]) == 1


# ---------------------------------------------------------------------------
# Output schema
# ---------------------------------------------------------------------------


async def test_output_schema_declares_optional_closed_coverage() -> None:
    async with catalog_env() as env:
        tools = {t.name: t for t in await env.client.list_tools()}
    schema = tools["search"].output_schema
    # FastMCP serves the schema with every definition inlined.
    pagination = next(
        s for s in schema["properties"]["pagination"]["anyOf"] if s.get("type") == "object"
    )
    assert "coverage" not in pagination.get("required", [])
    coverage = next(
        s for s in pagination["properties"]["coverage"]["anyOf"] if s.get("type") == "object"
    )
    assert {"type": "null"} in pagination["properties"]["coverage"]["anyOf"]
    assert coverage["additionalProperties"] is False
    assert coverage["properties"]["version"]["const"] == 1
    assert set(coverage["properties"]["query_status"]["enum"]) == {"complete", "partial"}
    assert set(coverage["properties"]["channels"]["items"]["enum"]) == {"record", "passage"}
    variants = coverage["properties"]["targets"]["items"]["anyOf"]
    done = next(v for v in variants if "hits" in v["properties"])
    gap = next(v for v in variants if "reason" in v["properties"])
    assert len(variants) == 2
    assert gap["additionalProperties"] is False
    assert set(gap["properties"]["status"]["enum"]) == {"skipped", "failed"}
    assert set(gap["properties"]["reason"]["enum"]) == REASONS
    assert set(gap["properties"]["next"]["enum"]) == NEXTS
    assert set(gap["required"]) == {"collection", "table", "channel", "status", "reason", "next"}
    assert done["additionalProperties"] is False
    assert done["properties"]["status"]["const"] == "completed"
    assert set(done["properties"]["channel"]["enum"]) == {"record", "passage"}
    assert "hits" in done["required"]
    # Served descriptions are public text: no internal requirement IDs.
    text = json.dumps(coverage)
    assert "SRCH" not in text and "PRD" not in text


async def test_tool_help_tells_older_clients_how_to_read_failed_tables() -> None:
    async with catalog_env() as env:
        tools = {t.name: t for t in await env.client.list_tools()}
    description = tools["search"].description
    assert "pagination.failed_tables > 0 the results are incomplete" in description
    assert "narrower scope" in description
    assert "pagination.coverage" in description
    assert description.endswith(config.TOOL_TRAILER)


def _error_beside_a_deadline(seed: int) -> tuple | None:
    """A no-completion scenario with a dispatched 500/400 failure and a
    dispatched timeout: (upstream_error key, its mode, timeout key)."""
    _scope, _sel, _plan, upstream, expected = random_scenario(random.Random(seed))
    if _completed(expected):
        return None
    failed = [k for k, v in expected.items() if v == "failed"]
    errors = [k for k in failed if upstream._fail.get(k) in (500, 400)]
    timeouts = [k for k in failed if upstream._fail.get(k) in ("timeout", "sql_interrupted")]
    if not errors or not timeouts:
        return None
    return errors[0], upstream._fail[errors[0]], timeouts[0]


async def test_replay_never_forgives_a_wrong_reason_beside_a_deadline_miss(
    ranking, _budget, monkeypatch
) -> None:
    """(f) Invariant (R16): on an error response (no target completed) each
    answered failure's class is still checked per target, on the same
    attempt as a real deadline miss. Here one target fails as a timeout
    instead of an upstream error while another misses the budget: the
    totals cancel out (one upstream_error lost, one deadline gained), so a
    count-only check would forgive it."""
    seed = next(s for s in range(8000, 12000) if _error_beside_a_deadline(s))
    wrong_key, mode, slow_key = _error_beside_a_deadline(seed)

    def before(upstream) -> None:
        upstream._fail[wrong_key] = "timeout"  # the wrong class of failure
        upstream._slow[slow_key] = 1.0  # a real deadline miss beside it

    def after(upstream, _result) -> None:
        upstream._fail[wrong_key] = mode  # the expectation reads the declared fault

    log = _perturb(monkeypatch, before=before, after=after)
    with pytest.raises(AssertionError):
        await run_with_timing_replay(seed, monkeypatch)
    assert log == [0], "no replay"
