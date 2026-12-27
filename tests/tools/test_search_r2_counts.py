"""SRCH-2 (second review, R06): "Treat contradictory totals and continuations
as incomplete evidence."

INVARIANT. A match count is reported only when everything in the upstream
answer agrees with it; when it does not, the usable hits are kept, the count
is null (absent from `upstream_total_hits`) and `limited` is true.

The first review rejected an impossible count, but read the SQL window count
(`_total`) from the FIRST row only, and ignored a continuation token:

- two ranked rows reporting `_total` 2 and 9 gave `hits=2`, `limited=false`;
- a table-API answer with two rows, a count of two and a non-empty `next`
  gave `limited=false`.

Now every row's window count is checked (same integer on every row), and a
continuation means more results exist: `limited=true`, and a count that the
continuation contradicts (not larger than the rows returned) is not reported.
"""

from __future__ import annotations

import httpx
import pytest

from mcp_zeeker import config
from tests.perf.catalog_upstream import PASSAGE, RECORD, CatalogUpstream, catalog_env
from tests.perf.harness import freeze_retrieved_at

pytestmark = pytest.mark.strict_fts_index

RANKED = ["bm25", "bm25_rrf"]
RANKINGS = ["legacy", *RANKED]
QUERY = "retention"
MISSING = object()  # the row has no `_total` key at all

# Per-row window counts that do not agree on one integer (two rows returned).
INCONSISTENT = {
    "reviewer_2_then_9": [2, 9],
    "9_then_2": [9, 2],
    "second_null": [2, None],
    "first_null": [None, 2],
    "second_missing": [2, MISSING],
    "first_missing": [MISSING, 2],
    "second_text": [2, "2"],
    "second_float": [2, 2.0],
    "second_bool": [2, True],
    "bool_and_int_one": [True, 1],
    "second_negative": [2, -2],
    "second_below_rows": [2, 1],
}
# What a table-API answer may carry in `next` when more rows exist — and
# malformed values, which cannot establish that everything was returned.
CONTINUATIONS = {
    "token": "eyJhZnRlciI6IDJ9",
    "number": 2,
    "true": True,
    "list": ["2"],
    "object": {"after": 2},
}
NO_CONTINUATION = {"null": None, "empty": "", "absent": MISSING}


@pytest.fixture(autouse=True)
def _frozen(monkeypatch) -> None:
    freeze_retrieved_at(monkeypatch)


class _Shaped(CatalogUpstream):
    """Rewrite ONE target's HTTP 200 answer: per-row `_total` values (SQL
    paths), the table-level count, and the `next` continuation."""

    def __init__(
        self,
        target: tuple[str, str, str],
        *,
        row_totals: list | None = None,
        count: object = MISSING,
        next_token: object = MISSING,
        drop_next: bool = False,
    ) -> None:
        super().__init__()
        self.shaped = target
        self.row_totals = row_totals
        self.count = count
        self.next_token = next_token
        self.drop_next = drop_next

    def _respond(self, seen, request):
        response = super()._respond(seen, request)
        if seen.target != self.shaped or seen.kind not in (RECORD, PASSAGE):
            return response
        body = response.json()
        if self.row_totals is not None:
            assert len(body["rows"]) == len(self.row_totals)
            for row, total in zip(body["rows"], self.row_totals, strict=True):
                if total is MISSING:
                    row.pop("_total", None)
                else:
                    row["_total"] = total
        if self.count is not MISSING:
            body["filtered_table_rows_count"] = self.count
        if self.next_token is not MISSING:
            body["next"] = self.next_token
        if self.drop_next:
            body.pop("next", None)
        return httpx.Response(200, json=body)


def _targets(coverage: dict) -> dict[tuple[str, str], dict]:
    return {(t["table"], t["channel"]): t for t in coverage["targets"]}


async def _call(env, **arguments):
    return await env.client.call_tool("search", {"query": QUERY, **arguments}, raise_on_error=False)


def _assert_unknown_count(covered, legacy, *, table: str, channel: str, total_key: str) -> None:
    """The usable hits are kept; the count is unknown; the search is limited."""
    assert not covered.is_error and not legacy.is_error
    coverage = covered.structured_content["pagination"]["coverage"]
    target = _targets(coverage)[(table, channel)]
    assert target["status"] == "completed"
    assert target["hits"] is None
    assert coverage["limited"] is True
    for response in (covered, legacy):
        pagination = response.structured_content["pagination"]
        assert total_key not in pagination["upstream_total_hits"]
        assert pagination["failed_tables"] == 0
        assert [r for r in response.structured_content["data"] if r["table"] == table]
        assert all(
            isinstance(v, int) and not isinstance(v, bool) and v >= 0
            for v in pagination["upstream_total_hits"].values()
        )
    # A legacy-shaped response keeps its shape: an unknown count is an absent key.
    assert "coverage" not in legacy.structured_content["pagination"]


# ---------------------------------------------------------------------------
# The window count is checked on every row (SQL paths)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ranked", RANKED)
@pytest.mark.parametrize("totals", list(INCONSISTENT))
async def test_record_rows_that_disagree_on_the_count_give_an_unknown_count(
    monkeypatch, ranked, totals
) -> None:
    """Invariant: a count is reported only when every row carries the same
    valid integer. The reviewer's 2-and-9 case and its siblings: either
    order, null, missing, text, float and bool on some rows."""
    monkeypatch.setattr(config, "SEARCH_RANKING", ranked)
    bad = ("pdpc", "guidance_by_topic", RECORD)
    async with catalog_env(_Shaped(bad, row_totals=INCONSISTENT[totals])) as env:
        covered = await _call(env, collections=["guidance"], limit=50)
        legacy = await _call(env, databases=["pdpc"], limit=50)
    _assert_unknown_count(
        covered,
        legacy,
        table="guidance_by_topic",
        channel="record",
        total_key="pdpc.guidance_by_topic",
    )
    # Both usable hits are served, and the sibling target's count is untouched.
    rows = [r for r in covered.structured_content["data"] if r["table"] == "guidance_by_topic"]
    assert len(rows) == 2
    coverage = covered.structured_content["pagination"]["coverage"]
    assert _targets(coverage)[("regulatory_guidance", "record")]["hits"] == 2
    assert coverage["query_status"] == "complete"


@pytest.mark.parametrize("ranked", RANKED)
@pytest.mark.parametrize("totals", ["reviewer_2_then_9", "second_missing", "second_bool"])
async def test_passage_rows_that_disagree_on_the_count_give_an_unknown_count(
    monkeypatch, ranked, totals
) -> None:
    """The same invariant on the passage (MaxP) path."""
    monkeypatch.setattr(config, "SEARCH_RANKING", ranked)
    bad = ("pdpc", "enforcement_decisions", PASSAGE)
    async with catalog_env(_Shaped(bad, row_totals=INCONSISTENT[totals])) as env:
        covered = await _call(env, collections=["enforcement"], limit=50)
        legacy = await _call(env, databases=["pdpc"], limit=50)
    _assert_unknown_count(
        covered,
        legacy,
        table="enforcement_decisions",
        channel="passage",
        total_key="pdpc.enforcement_decisions_fragments",
    )
    coverage = covered.structured_content["pagination"]["coverage"]
    assert _targets(coverage)[("enforcement_decisions", "record")]["hits"] == 2


@pytest.mark.parametrize("ranked", RANKED)
@pytest.mark.parametrize(("totals", "limited"), [([2, 2], False), ([9, 9], True)])
async def test_rows_that_agree_on_the_count_still_report_it(
    monkeypatch, ranked, totals, limited
) -> None:
    """Guard against over-correction: one integer on every row is a count."""
    monkeypatch.setattr(config, "SEARCH_RANKING", ranked)
    target = ("pdpc", "guidance_by_topic", RECORD)
    async with catalog_env(_Shaped(target, row_totals=totals)) as env:
        covered = await _call(env, collections=["guidance"], limit=50)
    pagination = covered.structured_content["pagination"]
    assert pagination["upstream_total_hits"]["pdpc.guidance_by_topic"] == totals[0]
    assert _targets(pagination["coverage"])[("guidance_by_topic", "record")]["hits"] == totals[0]
    assert pagination["coverage"]["limited"] is limited


# ---------------------------------------------------------------------------
# A continuation means more results exist (table API)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("token", list(CONTINUATIONS))
async def test_continuation_with_a_count_equal_to_the_rows_is_limited(monkeypatch, token) -> None:
    """Invariant: a non-empty `next` means more results exist. The reviewer's
    case — two rows, a count of two, a continuation — is limited, and the
    count the continuation contradicts is not reported."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "legacy")
    bad = ("pdpc", "guidance_by_topic", RECORD)
    async with catalog_env(_Shaped(bad, count=2, next_token=CONTINUATIONS[token])) as env:
        covered = await _call(env, collections=["guidance"], limit=50)
        legacy = await _call(env, databases=["pdpc"], limit=50)
    _assert_unknown_count(
        covered,
        legacy,
        table="guidance_by_topic",
        channel="record",
        total_key="pdpc.guidance_by_topic",
    )
    rows = [r for r in covered.structured_content["data"] if r["table"] == "guidance_by_topic"]
    assert len(rows) == 2


async def test_continuation_with_a_larger_count_keeps_the_count(monkeypatch) -> None:
    """A continuation and a count larger than the rows returned agree: the
    count is reported and the search is limited (as it already was)."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "legacy")
    target = ("pdpc", "guidance_by_topic", RECORD)
    async with catalog_env(_Shaped(target, count=45, next_token="eyJhZnRlciI6IDJ9")) as env:
        covered = await _call(env, collections=["guidance"], limit=50)
    pagination = covered.structured_content["pagination"]
    assert pagination["upstream_total_hits"]["pdpc.guidance_by_topic"] == 45
    assert pagination["coverage"]["limited"] is True


@pytest.mark.parametrize("ranking", RANKINGS)
@pytest.mark.parametrize("token", list(NO_CONTINUATION))
async def test_no_continuation_is_not_limited(monkeypatch, ranking, token) -> None:
    """Guard against over-correction: a null, empty or absent `next` with a
    count equal to the rows returned is a complete answer."""
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    target = ("pdpc", "guidance_by_topic", RECORD)
    value = NO_CONTINUATION[token]
    upstream = _Shaped(target, next_token=value, drop_next=value is MISSING)
    async with catalog_env(upstream) as env:
        covered = await _call(env, collections=["guidance"], limit=50)
    pagination = covered.structured_content["pagination"]
    assert pagination["upstream_total_hits"]["pdpc.guidance_by_topic"] == 2
    assert pagination["coverage"]["limited"] is False
    assert pagination["coverage"]["query_status"] == "complete"


@pytest.mark.parametrize("ranked", RANKED)
@pytest.mark.parametrize("channel", [RECORD, PASSAGE])
async def test_continuation_on_a_sql_answer_is_limited_too(monkeypatch, ranked, channel) -> None:
    """The SQL API has no continuation; an answer carrying one anyway is not
    a complete answer either (same rule on every path)."""
    monkeypatch.setattr(config, "SEARCH_RANKING", ranked)
    bad = ("pdpc", "enforcement_decisions", channel)
    async with catalog_env(_Shaped(bad, next_token="eyJhZnRlciI6IDJ9")) as env:
        covered = await _call(env, collections=["enforcement"], limit=50)
    coverage = covered.structured_content["pagination"]["coverage"]
    assert _targets(coverage)[("enforcement_decisions", channel)]["hits"] is None
    assert coverage["limited"] is True
    assert len(covered.structured_content["data"]) >= 1


# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([], 0),
        ([{"_total": 1}], 1),
        ([{"_total": 3}, {"_total": 3}], 3),
        ([{"_total": 2}, {"_total": 9}], None),
        ([{"_total": 2}, {}], None),
        ([{"_total": 2}, {"_total": None}], None),
        ([{"_total": True}], None),
        ([{"_total": 1}, {"_total": True}], None),
        ([{"_total": 2.0}, {"_total": 2.0}], None),
        ([{"_total": "2"}, {"_total": "2"}], None),
        ([{"_total": 1}, {"_total": 1}], None),  # fewer than the rows returned
    ],
)
def test_window_count_requires_one_valid_integer_on_every_row(rows, expected) -> None:
    from mcp_zeeker.core.search import _window_count

    assert _window_count(rows) == expected
