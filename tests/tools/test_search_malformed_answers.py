"""SRCH-2 (review comments 1 and 11): an HTTP 200 that is not a usable answer
is never a completed zero, and an impossible hit count is never reported.

Comment 1 — `{"ok": false, "error": "busy"}` with status 200 has no `rows`.
`result.get("rows") or []` read that (and a null or otherwise false `rows`)
as a successful empty list, so a search whose every target answered with an
error payload reported `complete`, zero hits and `failed_tables=0`. A search
answer must now be an object whose `rows` is a list of objects and which is
not an upstream error payload; anything else fails its target
(`upstream_error`). A legitimate `{"rows": []}` is still a completed zero.

Comment 11 — a total that is negative, not an integer, or smaller than the
number of rows the same answer returned cannot be true. The usable rows are
kept, the count is reported as unknown (`hits: null`, no
`upstream_total_hits` entry) and `limited` is true.
"""

from __future__ import annotations

import json

import httpx
import pytest
import structlog

from mcp_zeeker import config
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
UNAVAILABLE = "upstream_unavailable: all search targets failed"
QUERY = "retention"

# HTTP 200 bodies that are not a search answer.
NOT_AN_ANSWER = {
    "error_payload": {"ok": False, "error": UPSTREAM_ERROR_MARKER},
    "error_payload_with_rows": {"ok": False, "error": UPSTREAM_ERROR_MARKER, "rows": []},
    "error_text_with_rows": {"error": UPSTREAM_ERROR_MARKER, "rows": []},
    "not_ok_with_rows": {"ok": False, "rows": []},
    "rows_missing": {"truncated": False, "filtered_table_rows_count": 0},
    "rows_null": {"rows": None, "filtered_table_rows_count": 0},
    "rows_false": {"rows": False},
    "rows_zero": {"rows": 0},
    "rows_empty_string": {"rows": ""},
    "rows_empty_object": {"rows": {}},
    "empty_object": {},
    "json_list": [],
    "json_null": None,
}
# The two shapes of a legitimate empty answer (table API and SQL API).
EMPTY_ANSWERS = {
    "table_api": {"rows": [], "truncated": False, "filtered_table_rows_count": 0},
    "sql_api": {"rows": [], "truncated": False},
    "ok_true": {"ok": True, "rows": [], "truncated": False, "filtered_table_rows_count": 0},
    "error_null": {"rows": [], "error": None, "truncated": False, "filtered_table_rows_count": 0},
}


@pytest.fixture(autouse=True)
def _frozen(monkeypatch) -> None:
    freeze_retrieved_at(monkeypatch)


@pytest.fixture(params=RANKINGS)
def ranking(request, monkeypatch) -> str:
    monkeypatch.setattr(config, "SEARCH_RANKING", request.param)
    return request.param


class _Body(CatalogUpstream):
    """Answer the chosen search targets with a fixed HTTP 200 body."""

    def __init__(self, body: object, *, only: set[tuple[str, str, str]] | None = None) -> None:
        super().__init__()
        self.body = body
        self.only = only

    def _respond(self, seen, request):
        if seen.kind in (RECORD, PASSAGE) and (self.only is None or seen.target in self.only):
            return httpx.Response(200, content=json.dumps(self.body).encode())
        return super()._respond(seen, request)


def _targets(coverage: dict) -> dict[tuple[str, str], dict]:
    return {(t["table"], t["channel"]): t for t in coverage["targets"]}


async def _call(env, **arguments):
    return await env.client.call_tool("search", {"query": QUERY, **arguments}, raise_on_error=False)


# ---------------------------------------------------------------------------
# Comment 1 — a legitimate empty answer stays a completed zero
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shape", list(EMPTY_ANSWERS))
async def test_legitimate_empty_rows_is_a_completed_zero(ranking, shape) -> None:
    if ranking == "legacy" and shape == "sql_api":
        pytest.skip("the table API reports a count; an answer without one is an unknown total")
    async with catalog_env(_Body(EMPTY_ANSWERS[shape])) as env:
        covered = await _call(env, collections=["guidance"])
        legacy = await _call(env, databases=["pdpc"])
    assert not covered.is_error and not legacy.is_error
    pagination = covered.structured_content["pagination"]
    coverage = pagination["coverage"]
    assert coverage["query_status"] == "complete"
    assert coverage["limited"] is False
    assert [(t["status"], t["hits"]) for t in coverage["targets"]] == [("completed", 0)] * 2
    assert pagination["failed_tables"] == 0
    assert pagination["upstream_total_hits"] == {
        "pdpc.guidance_by_topic": 0,
        "pdpc.regulatory_guidance": 0,
    }
    assert covered.structured_content["data"] == []
    legacy_pagination = legacy.structured_content["pagination"]
    assert "coverage" not in legacy_pagination
    assert legacy_pagination["failed_tables"] == 0
    assert set(legacy_pagination["upstream_total_hits"].values()) == {0}


# ---------------------------------------------------------------------------
# Comment 1 — one malformed target beside a good one is partial
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shape", list(NOT_AN_ANSWER))
async def test_malformed_target_beside_a_good_one_is_partial(ranking, shape) -> None:
    bad = ("pdpc", "guidance_by_topic", RECORD)
    async with catalog_env(_Body(NOT_AN_ANSWER[shape], only={bad})) as env:
        covered = await _call(env, collections=["guidance"])
        legacy = await _call(env, databases=["pdpc"])
    assert not covered.is_error, covered.content[0].text[:200]
    assert not legacy.is_error, legacy.content[0].text[:200]
    for response in (covered, legacy):
        assert UPSTREAM_ERROR_MARKER not in response.content[0].text
        pagination = response.structured_content["pagination"]
        assert pagination["failed_tables"] == 1
        assert "pdpc.guidance_by_topic" not in pagination["upstream_total_hits"]
        tables = {r["table"] for r in response.structured_content["data"]}
        assert "guidance_by_topic" not in tables and "regulatory_guidance" in tables
    coverage = covered.structured_content["pagination"]["coverage"]
    assert coverage["query_status"] == "partial"
    assert _targets(coverage)[("guidance_by_topic", "record")] == {
        "collection": "guidance",
        "table": "guidance_by_topic",
        "channel": "record",
        "status": "failed",
        "reason": "upstream_error",
        "next": "retry_later",
    }
    assert _targets(coverage)[("regulatory_guidance", "record")]["status"] == "completed"
    assert "coverage" not in legacy.structured_content["pagination"]


@pytest.mark.parametrize("ranked", ["bm25", "bm25_rrf"])
@pytest.mark.parametrize("shape", ["error_payload", "rows_missing", "rows_null"])
async def test_malformed_passage_answer_fails_only_the_passage_target(
    monkeypatch, ranked, shape
) -> None:
    """The passage path reads rows through the same check as the record path."""
    monkeypatch.setattr(config, "SEARCH_RANKING", ranked)
    bad = ("pdpc", "enforcement_decisions", PASSAGE)
    async with catalog_env(_Body(NOT_AN_ANSWER[shape], only={bad})) as env:
        covered = await _call(env, collections=["enforcement"])
        legacy = await _call(env, databases=["pdpc"])
    assert not covered.is_error and not legacy.is_error
    coverage = covered.structured_content["pagination"]["coverage"]
    targets = _targets(coverage)
    assert targets[("enforcement_decisions", "passage")]["status"] == "failed"
    assert targets[("enforcement_decisions", "passage")]["reason"] == "upstream_error"
    assert targets[("enforcement_decisions", "record")]["status"] == "completed"
    assert coverage["query_status"] == "partial"
    for response in (covered, legacy):
        pagination = response.structured_content["pagination"]
        assert pagination["failed_tables"] == 1
        assert "pdpc.enforcement_decisions_fragments" not in pagination["upstream_total_hits"]
        assert UPSTREAM_ERROR_MARKER not in response.content[0].text


# ---------------------------------------------------------------------------
# Comment 1 — every target malformed is an error, never a successful zero
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shape", list(NOT_AN_ANSWER))
@pytest.mark.parametrize(
    "scope",
    [
        {"collections": ["guidance"]},
        {"databases": ["pdpc"]},
        {"databases": ["pdpc"], "include_coverage": True},
        {},
    ],
    ids=["collection", "database-legacy", "database-coverage", "default-legacy"],
)
async def test_all_targets_malformed_is_upstream_unavailable(ranking, shape, scope) -> None:
    structlog.contextvars.bind_contextvars(request_id="rid-malformed-1")
    try:
        async with catalog_env(_Body(NOT_AN_ANSWER[shape])) as env:
            result = await _call(env, **scope)
    finally:
        structlog.contextvars.unbind_contextvars("request_id")
    assert result.is_error, "an all-malformed search must not succeed"
    assert result.structured_content is None
    assert [c.text for c in result.content] == [f"{UNAVAILABLE} [request_id: rid-malformed-1]"]


# ---------------------------------------------------------------------------
# Comment 11 — impossible totals
# ---------------------------------------------------------------------------

IMPOSSIBLE_TOTALS = {
    "negative": -1,
    "smaller_than_rows": 1,  # two rows are returned
    "float": 2.0,
    "text": "2",
    "bool": True,
    "list": [2],
}


class _Total(CatalogUpstream):
    """Report `total` as the match count of one target, on whichever field
    the path reads (`filtered_table_rows_count`, or `_total` on SQL rows)."""

    def __init__(self, total: object, target: tuple[str, str, str]) -> None:
        super().__init__()
        self.total = total
        self.bad = target

    def _respond(self, seen, request):
        response = super()._respond(seen, request)
        if seen.target != self.bad or seen.kind not in (RECORD, PASSAGE):
            return response
        body = response.json()
        if "sql" in request.url.params:
            for row in body["rows"]:
                row["_total"] = self.total
        else:
            body["filtered_table_rows_count"] = self.total
        return httpx.Response(200, json=body)


@pytest.mark.parametrize("total", list(IMPOSSIBLE_TOTALS))
async def test_impossible_record_total_is_unknown_and_limited(ranking, total) -> None:
    bad = ("pdpc", "guidance_by_topic", RECORD)
    async with catalog_env(_Total(IMPOSSIBLE_TOTALS[total], bad)) as env:
        covered = await _call(env, collections=["guidance"], limit=50)
        legacy = await _call(env, databases=["pdpc"], limit=50)
    assert not covered.is_error and not legacy.is_error
    coverage = covered.structured_content["pagination"]["coverage"]
    # The usable hits are kept and the target still completed …
    assert _targets(coverage)[("guidance_by_topic", "record")] == {
        "collection": "guidance",
        "table": "guidance_by_topic",
        "channel": "record",
        "status": "completed",
        "hits": None,  # … with an unknown count, never the impossible one
    }
    assert coverage["limited"] is True
    assert coverage["query_status"] == "complete"
    # The sibling target's sane total is untouched.
    assert _targets(coverage)[("regulatory_guidance", "record")]["hits"] == 2
    for response in (covered, legacy):
        pagination = response.structured_content["pagination"]
        assert "pdpc.guidance_by_topic" not in pagination["upstream_total_hits"]
        assert pagination["upstream_total_hits"]["pdpc.regulatory_guidance"] == 2
        assert pagination["failed_tables"] == 0
        rows = [r for r in response.structured_content["data"] if r["table"] == "guidance_by_topic"]
        assert len(rows) == 2
    # A legacy response keeps its shape: an unknown count is an absent key.
    assert "coverage" not in legacy.structured_content["pagination"]
    assert all(
        isinstance(v, int) and not isinstance(v, bool) and v >= 0
        for v in legacy.structured_content["pagination"]["upstream_total_hits"].values()
    )


@pytest.mark.parametrize("ranked", ["bm25", "bm25_rrf"])
@pytest.mark.parametrize("total", ["negative", "smaller_than_rows", "text"])
async def test_impossible_passage_total_is_unknown_and_limited(monkeypatch, ranked, total) -> None:
    monkeypatch.setattr(config, "SEARCH_RANKING", ranked)
    bad = ("pdpc", "enforcement_decisions", PASSAGE)
    async with catalog_env(_Total(IMPOSSIBLE_TOTALS[total], bad)) as env:
        covered = await _call(env, collections=["enforcement"], limit=50)
        legacy = await _call(env, databases=["pdpc"], limit=50)
    coverage = covered.structured_content["pagination"]["coverage"]
    targets = _targets(coverage)
    assert targets[("enforcement_decisions", "passage")]["status"] == "completed"
    assert targets[("enforcement_decisions", "passage")]["hits"] is None
    assert targets[("enforcement_decisions", "record")]["hits"] == 2
    assert coverage["limited"] is True
    for response in (covered, legacy):
        totals = response.structured_content["pagination"]["upstream_total_hits"]
        assert "pdpc.enforcement_decisions_fragments" not in totals
        assert totals["pdpc.enforcement_decisions"] == 2


async def test_a_consistent_total_is_still_reported(ranking) -> None:
    """Guard against over-correction: equal to, or larger than, the rows
    returned is a possible total and is reported as before."""
    upstream = CatalogUpstream()
    upstream.set_hits("pdpc", "guidance_by_topic", rows=2, total=2)
    upstream.set_hits("pdpc", "regulatory_guidance", rows=2, total=45)
    async with catalog_env(upstream) as env:
        covered = await _call(env, collections=["guidance"], limit=50)
    pagination = covered.structured_content["pagination"]
    assert pagination["upstream_total_hits"] == {
        "pdpc.guidance_by_topic": 2,
        "pdpc.regulatory_guidance": 45,
    }
    targets = _targets(pagination["coverage"])
    assert targets[("guidance_by_topic", "record")]["hits"] == 2
    assert targets[("regulatory_guidance", "record")]["hits"] == 45
