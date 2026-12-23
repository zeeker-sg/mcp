"""SRCH-1 (second review, R08): "Preserve the primary source on exact rank
ties."

INVARIANT. In a ranked merge, when a primary record and rows derived from it
tie exactly — the same rank in their own lists, the same URL, an equal
score — the primary record (the judgment) is listed before the derived rows
(case note, case metadata, extracted issue), and the tie is settled before
the result is clipped to `limit`.

`bm25_rrf` already did this. Plain `bm25` merges round-robin in dispatch
order, databases alphabetically, so `sg-law-cookies` (case notes) came before
`zeeker-judgements`: with a case note and its judgment tied at rank 1,
`limit=1` returned the case note.

The rule is deliberately narrow, the same one `bm25_rrf` applies:
- same URL only — rows about different documents keep their order;
- an EXACT tie only — a derived row that ranks or scores better stays first
  (scores of different tables are not otherwise compared);
- no score, no tie — `legacy` rows have no score and keep their order.
"""

from __future__ import annotations

import httpx
import pytest

from mcp_zeeker import config
from mcp_zeeker.core.search import _round_robin_merge
from tests.perf.catalog_upstream import PASSAGE, RECORD, CatalogUpstream, catalog_env
from tests.perf.harness import freeze_retrieved_at

pytestmark = pytest.mark.strict_fts_index

JUDGMENT = "https://www.elitigation.sg/gd/s/2026_SGHC_10"
OTHER = "https://www.elitigation.sg/gd/s/2026_SGHC_11"
THIRD = "https://www.elitigation.sg/gd/s/2026_SGHC_12"
NOTES = ("sg-law-cookies", "cookies")  # case_summary: derived
ISSUES = ("sg-law-cookies", "judgment_issues")  # case_summary: derived
METADATA = ("sg-law-cookies", "judgments")  # case_metadata: derived
JUDGMENTS = ("zeeker-judgements", "judgments")  # court_decision: primary
SCOPE = {"collections": ["case-notes", "judgments"]}


@pytest.fixture(autouse=True)
def _frozen(monkeypatch) -> None:
    freeze_retrieved_at(monkeypatch)


class _Scored(CatalogUpstream):
    """The catalog upstream with chosen scores: `hits(table, channel, [(url,
    score), ...])` serves those rows, in that order, with those `_score`s."""

    def __init__(self) -> None:
        super().__init__(rows=0)
        self._scores: dict[tuple[str, str, str], list[float]] = {}

    def hits(self, table: tuple[str, str], pairs: list[tuple[str, float]], channel: str = RECORD):
        db, name = table
        rows = []
        for url, _ in pairs:
            row = {c: f"{name} {c}" for c in self._columns(db, name)}
            row.update(source_url=url, id=f"id of {url}")
            for column in row:
                if "date" in column:
                    row[column] = "2026-01-05"
            rows.append(row)
        self.set_rows(db, name, channel, rows)
        self._scores[(db, name, channel)] = [score for _, score in pairs]

    def _respond(self, seen, request):
        response = super()._respond(seen, request)
        scores = self._scores.get(seen.target)
        if scores is None or "sql" not in request.url.params:
            return response
        body = response.json()
        for row, score in zip(body["rows"], scores, strict=False):
            row["_score"] = score
        return httpx.Response(200, json=body)


def _keys(result) -> list[tuple[str, str, str]]:
    return [(r["database"], r["table"], r["url"]) for r in result.structured_content["data"]]


async def _search(env, **arguments):
    return await env.client.call_tool("search", {"query": "retention", **SCOPE, **arguments})


# ---------------------------------------------------------------------------
# The reviewer's case and its regression pair
# ---------------------------------------------------------------------------


async def test_exact_tie_at_limit_one_returns_the_judgment(monkeypatch) -> None:
    """Invariant: on an exact tie the primary record comes first, BEFORE the
    limit is applied. A case note and its judgment tie at rank 1 with an
    equal score: `limit=1` returns the judgment, in plain `bm25` as in
    `bm25_rrf`."""
    for ranking in ("bm25", "bm25_rrf"):
        monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
        up = _Scored()
        up.hits(NOTES, [(JUDGMENT, -4.0)])
        up.hits(JUDGMENTS, [(JUDGMENT, -4.0)])
        async with catalog_env(up) as env:
            one = await _search(env, limit=1)
            both = await _search(env, limit=20)
        assert _keys(one) == [(*JUDGMENTS, JUDGMENT)], ranking
        assert _keys(both) == [(*JUDGMENTS, JUDGMENT), (*NOTES, JUDGMENT)], ranking
        coverage = one.structured_content["pagination"]["coverage"]
        assert coverage["limited"] is True  # two pieces of evidence, room for one


@pytest.mark.parametrize(
    ("note_score", "judgment_score"),
    [(-9.0, -4.0), (-4.0, -9.0), (-4.0, -4.000001)],
    ids=["note_scores_better", "judgment_scores_better", "almost_equal"],
)
async def test_unequal_scores_are_not_a_tie(monkeypatch, note_score, judgment_score) -> None:
    """Only an EXACT tie is reordered. With unequal scores at the same rank
    the round-robin order stands (scores of different tables are not
    compared): the case note, dispatched first, stays first."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25")
    up = _Scored()
    up.hits(NOTES, [(JUDGMENT, note_score)])
    up.hits(JUDGMENTS, [(JUDGMENT, judgment_score)])
    async with catalog_env(up) as env:
        one = await _search(env, limit=1)
    assert _keys(one) == [(*NOTES, JUDGMENT)]


async def test_case_note_that_outranks_the_judgment_stays_first(monkeypatch) -> None:
    """A case note at rank 1 of its list outranks a judgment at rank 2 of
    its own: the case note is served first whatever the scores."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25")
    up = _Scored()
    up.hits(NOTES, [(JUDGMENT, -4.0)])
    up.hits(JUDGMENTS, [(OTHER, -9.0), (JUDGMENT, -4.0)])
    async with catalog_env(up) as env:
        one = await _search(env, limit=1)
        all_rows = await _search(env, limit=20)
    assert _keys(one) == [(*NOTES, JUDGMENT)]
    assert _keys(all_rows) == [
        (*NOTES, JUDGMENT),
        (*JUDGMENTS, OTHER),
        (*JUDGMENTS, JUDGMENT),
    ]


# ---------------------------------------------------------------------------
# Siblings
# ---------------------------------------------------------------------------


async def test_every_derived_source_yields_to_the_judgment(monkeypatch) -> None:
    """Case note, extracted issue and case metadata all tie with the
    judgment: the judgment is first and the derived rows keep their order."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25")
    up = _Scored()
    for table in (NOTES, ISSUES, METADATA, JUDGMENTS):
        up.hits(table, [(JUDGMENT, -4.0)])
    async with catalog_env(up) as env:
        result = await _search(env, limit=20)
        one = await _search(env, limit=1)
    assert _keys(result) == [
        (*JUDGMENTS, JUDGMENT),
        (*NOTES, JUDGMENT),
        (*ISSUES, JUDGMENT),
        (*METADATA, JUDGMENT),
    ]
    assert _keys(one) == [(*JUDGMENTS, JUDGMENT)]


async def test_tie_in_a_later_round_is_settled_before_the_clip(monkeypatch) -> None:
    """The tie is at rank 2 and the limit cuts that round in half: the slot
    that is left goes to the judgment."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25")
    up = _Scored()
    up.hits(NOTES, [(OTHER, -9.0), (JUDGMENT, -4.0)])
    up.hits(JUDGMENTS, [(THIRD, -9.0), (JUDGMENT, -4.0)])
    async with catalog_env(up) as env:
        result = await _search(env, limit=3)
    assert _keys(result) == [(*NOTES, OTHER), (*JUDGMENTS, THIRD), (*JUDGMENTS, JUDGMENT)]


async def test_tie_between_a_passage_hit_and_a_case_note(monkeypatch) -> None:
    """A judgment found through a passage is still the primary record."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25")
    up = _Scored()
    up.hits(NOTES, [(JUDGMENT, -4.0)])
    up.hits(JUDGMENTS, [(JUDGMENT, -4.0)], channel=PASSAGE)
    async with catalog_env(up) as env:
        one = await _search(env, limit=1)
    assert _keys(one) == [(*JUDGMENTS, JUDGMENT)]


async def test_equal_scores_at_different_urls_keep_their_order(monkeypatch) -> None:
    """Same rank and score, different documents: not a tie between a record
    and something derived from it. Order unchanged."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25")
    up = _Scored()
    up.hits(NOTES, [(OTHER, -4.0)])
    up.hits(JUDGMENTS, [(JUDGMENT, -4.0)])
    async with catalog_env(up) as env:
        result = await _search(env, limit=20)
    assert _keys(result) == [(*NOTES, OTHER), (*JUDGMENTS, JUDGMENT)]


async def test_legacy_order_is_unchanged(monkeypatch) -> None:
    """Legacy rows carry no score: there is no tie to settle, and the
    3171d2f order (dispatch order) is kept exactly."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "legacy")
    up = _Scored()
    up.hits(NOTES, [(JUDGMENT, -4.0)])
    up.hits(JUDGMENTS, [(JUDGMENT, -4.0)])
    async with catalog_env(up) as env:
        result = await _search(env, limit=20)
        one = await _search(env, limit=1)
    assert all(r["_score"] is None for r in result.structured_content["data"])
    assert _keys(result) == [(*NOTES, JUDGMENT), (*JUDGMENTS, JUDGMENT)]
    assert _keys(one) == [(*NOTES, JUDGMENT)]


# ---------------------------------------------------------------------------
# The merge itself
# ---------------------------------------------------------------------------


def _row(table: tuple[str, str], url: str | None, score: object) -> dict:
    return {"database": table[0], "table": table[1], "url": url, "_score": score}


def _merge(lists: dict[tuple[str, str], list[dict]], limit: int = 20) -> list[tuple]:
    return [(r["database"], r["table"], r["url"]) for r in _round_robin_merge(lists, limit)]


@pytest.mark.parametrize(
    ("note", "judgment", "judgment_first"),
    [
        ((JUDGMENT, -4.0), (JUDGMENT, -4.0), True),
        ((JUDGMENT, -4), (JUDGMENT, -4.0), True),  # equal numbers
        ((JUDGMENT, None), (JUDGMENT, None), False),  # no score: no tie
        ((JUDGMENT, -4.0), (JUDGMENT, None), False),
        ((None, -4.0), (None, -4.0), False),  # no URL: no shared document
        ((JUDGMENT, -4.0), (OTHER, -4.0), False),
        ((JUDGMENT, -4.0), (JUDGMENT, -3.0), False),
    ],
    ids=[
        "tie",
        "tie_int_float",
        "no_scores",
        "one_score",
        "no_urls",
        "urls_differ",
        "scores_differ",
    ],
)
def test_round_robin_tie_rule(note, judgment, judgment_first) -> None:
    lists = {NOTES: [_row(NOTES, *note)], JUDGMENTS: [_row(JUDGMENTS, *judgment)]}
    first = _merge(lists, limit=1)[0]
    assert (first[:2] == JUDGMENTS) is judgment_first


def test_round_robin_two_primary_records_keep_their_order() -> None:
    """Both rows are primary records: nothing to prefer."""
    hansard = ("sg-parliament", "hansard_reports")
    lists = {
        hansard: [_row(hansard, JUDGMENT, -4.0)],
        JUDGMENTS: [_row(JUDGMENTS, JUDGMENT, -4.0)],
    }
    assert [k[:2] for k in _merge(lists)] == [hansard, JUDGMENTS]


def test_round_robin_only_the_tied_rows_move() -> None:
    """Rows of the same round that are not part of the tie keep their slots."""
    headlines = ("sglawwatch", "headlines")
    lists = {
        NOTES: [_row(NOTES, JUDGMENT, -4.0)],
        headlines: [_row(headlines, OTHER, -4.0)],
        JUDGMENTS: [_row(JUDGMENTS, JUDGMENT, -4.0)],
    }
    assert _merge(lists) == [
        (*JUDGMENTS, JUDGMENT),
        (*headlines, OTHER),
        (*NOTES, JUDGMENT),
    ]
