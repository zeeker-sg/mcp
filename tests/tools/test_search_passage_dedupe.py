"""SRCH-1 (review comment 10): "Deduplicate passage and parent hits for the
same record. Keep distinct evidence types separate when both match the same
URL."

In plain `bm25` the round-robin merge treated a judgment's record list and
its passage list as unrelated lists, so a judgment that matched both was
returned twice and the second copy could push another source out of the
result limit. `bm25_rrf` already returned it once (fusion). This was the
3171d2f behaviour of `bm25` too.

A passage hit is now folded into its OWN parent record before the limit is
applied: same database, same public table, same parent key, one from the
record list and one from that table's passage list. Nothing else is folded —
a case note or a commentary that links to the same judgment is different
evidence and stays its own row, and two rows of one list that share a URL are
still two records.

Second review (R02): the identity is the declared parent key, not the URL
(tests/tools/test_search_r2_parent_identity.py). The rows here therefore
carry a parent key per judgment, as real rows do: one URL, one `id`.
"""

from __future__ import annotations

import pytest

from mcp_zeeker import config
from tests.perf.catalog_upstream import PASSAGE, RECORD, CatalogUpstream, catalog_env
from tests.perf.harness import freeze_retrieved_at

pytestmark = pytest.mark.strict_fts_index

RANKED = ["bm25", "bm25_rrf"]
JUDGMENT = "https://www.elitigation.sg/gd/s/2026_SGHC_10"
OTHER_JUDGMENT = "https://www.elitigation.sg/gd/s/2026_SGHC_11"
HEADLINE = "https://news.example.test/headline-1"


@pytest.fixture(autouse=True)
def _frozen(monkeypatch) -> None:
    freeze_retrieved_at(monkeypatch)


def _row(upstream: CatalogUpstream, db: str, table: str, url_column: str, url: str) -> dict:
    row = {c: f"{table} {c}" for c in upstream._columns(db, table)}
    row[url_column] = url
    # One record per URL in these scenarios: its parent key follows the URL.
    row["id"] = f"id of {url}"
    for column in row:
        if "date" in column:
            row[column] = "2026-01-05"
    return row


def _upstream(*, passage_urls: list[str]) -> CatalogUpstream:
    """One judgment that matches as a record; passages of `passage_urls`; a
    case note that links to the same judgment; and one unrelated headline.
    Every other target answers with no rows."""
    upstream = CatalogUpstream(rows=0)
    judgment = _row(upstream, "zeeker-judgements", "judgments", "source_url", JUDGMENT)
    upstream.set_rows("zeeker-judgements", "judgments", RECORD, [judgment])
    upstream.set_rows(
        "zeeker-judgements",
        "judgments",
        PASSAGE,
        [
            _row(upstream, "zeeker-judgements", "judgments", "source_url", url)
            for url in passage_urls
        ],
    )
    upstream.set_rows(
        "sg-law-cookies",
        "cookies",
        RECORD,
        [_row(upstream, "sg-law-cookies", "cookies", "source_url", JUDGMENT)],
    )
    upstream.set_rows(
        "sglawwatch",
        "headlines",
        RECORD,
        [_row(upstream, "sglawwatch", "headlines", "source_link", HEADLINE)],
    )
    return upstream


def _keys(result) -> list[tuple[str, str, str]]:
    return [(r["database"], r["table"], r["url"]) for r in result.structured_content["data"]]


async def _search(env, **arguments):
    return await env.client.call_tool("search", {"query": "retention", **arguments})


@pytest.mark.parametrize("ranking", RANKED)
async def test_parent_and_its_passage_are_one_row(monkeypatch, ranking) -> None:
    """A matching judgment and a matching passage of that judgment are one
    row in both ranked modes."""
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    async with catalog_env(_upstream(passage_urls=[JUDGMENT])) as env:
        result = await _search(env, limit=20, include_coverage=True)
    keys = _keys(result)
    assert keys.count(("zeeker-judgements", "judgments", JUDGMENT)) <= 1
    assert ("sglawwatch", "headlines", HEADLINE) in keys
    # A case note that links to the same judgment is different evidence. In
    # `bm25` it is always its own row; in `bm25_rrf` that separation is the
    # fusion-group identity (config.SEARCH_RRF_SEPARATE_SOURCES, EVID-1).
    if ranking == "bm25" or getattr(config, "SEARCH_RRF_SEPARATE_SOURCES", False):
        assert sorted(keys) == sorted(
            [
                ("zeeker-judgements", "judgments", JUDGMENT),
                ("sg-law-cookies", "cookies", JUDGMENT),
                ("sglawwatch", "headlines", HEADLINE),
            ]
        )
        # Nothing was cut off: three pieces of evidence, limit 20.
        assert result.structured_content["pagination"]["coverage"]["limited"] is False
    else:
        # URL-only fusion: everything at the judgment's URL is one row.
        assert [k[2] for k in keys].count(JUDGMENT) == 1


async def test_duplicate_no_longer_displaces_another_source(monkeypatch) -> None:
    """A matching judgment, its passage and a case note about it, plus a
    second case note. With limit=3 the passage copy of the judgment used to
    take the third slot and the second case note was cut off; the freed slot
    now goes to it."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25")
    upstream = CatalogUpstream(rows=0)
    second_note = "https://www.elitigation.sg/gd/s/2026_SGHC_99"
    upstream.set_rows(
        "zeeker-judgements",
        "judgments",
        RECORD,
        [_row(upstream, "zeeker-judgements", "judgments", "source_url", JUDGMENT)],
    )
    upstream.set_rows(
        "zeeker-judgements",
        "judgments",
        PASSAGE,
        [_row(upstream, "zeeker-judgements", "judgments", "source_url", JUDGMENT)],
    )
    upstream.set_rows(
        "sg-law-cookies",
        "cookies",
        RECORD,
        [
            _row(upstream, "sg-law-cookies", "cookies", "source_url", url)
            for url in (JUDGMENT, second_note)
        ],
    )
    async with catalog_env(upstream) as env:
        result = await _search(env, limit=3, include_coverage=True)
        legacy_shape = await _search(env, limit=3)
    for response in (result, legacy_shape):
        assert _keys(response) == [
            ("sg-law-cookies", "cookies", JUDGMENT),
            ("zeeker-judgements", "judgments", JUDGMENT),
            ("sg-law-cookies", "cookies", second_note),
        ]
    # All three pieces of evidence fit, so the response is not limited: the
    # count is taken after the fold, not before.
    assert result.structured_content["pagination"]["coverage"]["limited"] is False
    # Totals still describe each target separately (record 1, passage 1).
    totals = result.structured_content["pagination"]["upstream_total_hits"]
    assert totals["zeeker-judgements.judgments"] == 1
    assert totals["zeeker-judgements.judgments_fragments"] == 1


async def test_passage_of_a_different_judgment_is_kept(monkeypatch) -> None:
    """Only a passage of the SAME record folds. A passage whose parent did
    not match as a record is its own row."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25")
    async with catalog_env(_upstream(passage_urls=[OTHER_JUDGMENT, JUDGMENT])) as env:
        result = await _search(env, limit=20)
    assert sorted(_keys(result)) == sorted(
        [
            ("zeeker-judgements", "judgments", JUDGMENT),
            ("zeeker-judgements", "judgments", OTHER_JUDGMENT),
            ("sg-law-cookies", "cookies", JUDGMENT),
            ("sglawwatch", "headlines", HEADLINE),
        ]
    )


async def test_better_ranked_copy_is_the_one_kept(monkeypatch) -> None:
    """The copy that ranked better in its own list is kept, so folding never
    demotes the evidence: the judgment is 3rd in its record list and 1st in
    its passage list, and is served in the first round. There it ties
    exactly with the case note about it (same URL, same score), so the
    judgment — the primary record — is listed first (second review, R08)."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25")
    upstream = _upstream(passage_urls=[JUDGMENT])
    third = "https://www.elitigation.sg/gd/s/2026_SGHC_12"
    upstream.set_rows(
        "zeeker-judgements",
        "judgments",
        RECORD,
        [
            _row(upstream, "zeeker-judgements", "judgments", "source_url", url)
            for url in (OTHER_JUDGMENT, third, JUDGMENT)
        ],
    )
    async with catalog_env(upstream) as env:
        result = await _search(env, limit=20)
    assert _keys(result) == [
        ("zeeker-judgements", "judgments", JUDGMENT),
        ("sglawwatch", "headlines", HEADLINE),
        ("zeeker-judgements", "judgments", OTHER_JUDGMENT),
        ("sg-law-cookies", "cookies", JUDGMENT),
        ("zeeker-judgements", "judgments", third),
    ]


async def test_rank_tie_keeps_the_primary_record(monkeypatch) -> None:
    """Record and passage both rank first: the record row is the one served
    (its snippet), and the passage copy is dropped. The record also ties
    exactly with the case note about it, and is listed before it (R08)."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25")
    upstream = _upstream(passage_urls=[JUDGMENT, OTHER_JUDGMENT])
    async with catalog_env(upstream) as env:
        result = await _search(env, limit=20)
    assert _keys(result) == [
        ("zeeker-judgements", "judgments", JUDGMENT),
        ("sglawwatch", "headlines", HEADLINE),
        ("sg-law-cookies", "cookies", JUDGMENT),
        ("zeeker-judgements", "judgments", OTHER_JUDGMENT),
    ]


async def test_rank_tie_serves_the_record_copy_not_the_passage_copy(monkeypatch) -> None:
    """Same tie, told apart by content: the record and its passage both rank
    first in their lists, and the row served is the record's own."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25")
    upstream = _upstream(passage_urls=[])
    record = _row(upstream, "zeeker-judgements", "judgments", "source_url", JUDGMENT)
    record["case_name"] = "Record copy"
    passage = _row(upstream, "zeeker-judgements", "judgments", "source_url", JUDGMENT)
    passage["case_name"] = "Passage copy"
    upstream.set_rows("zeeker-judgements", "judgments", RECORD, [record])
    upstream.set_rows("zeeker-judgements", "judgments", PASSAGE, [passage])
    async with catalog_env(upstream) as env:
        result = await _search(env, limit=20)
    titles = [
        r["title"]
        for r in result.structured_content["data"]
        if (r["table"], r["url"]) == ("judgments", JUDGMENT)
    ]
    assert titles == ["Record copy"]


async def test_two_records_of_one_list_sharing_a_url_are_not_folded(monkeypatch) -> None:
    """Folding is across a record list and its own passage list only: two
    guidance rows with one URL are still two records."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25")
    upstream = CatalogUpstream(rows=0)
    shared = "https://www.pdpc.gov.sg/guidance/shared"
    rows = [_row(upstream, "pdpc", "guidance_by_topic", "page_url", shared) for _ in range(2)]
    rows[0]["title"], rows[1]["title"] = "First document", "Second document"
    upstream.set_rows("pdpc", "guidance_by_topic", RECORD, rows)
    async with catalog_env(upstream) as env:
        result = await _search(env, collections=["guidance"], limit=20)
    assert sorted(r["title"] for r in result.structured_content["data"]) == [
        "First document",
        "Second document",
    ]


async def test_legacy_ranking_is_untouched(monkeypatch) -> None:
    """No passage channel in legacy mode: nothing to fold, same rows."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "legacy")
    async with catalog_env(_upstream(passage_urls=[JUDGMENT])) as env:
        result = await _search(env, limit=20)
    assert sorted(_keys(result)) == sorted(
        [
            ("zeeker-judgements", "judgments", JUDGMENT),
            ("sg-law-cookies", "cookies", JUDGMENT),
            ("sglawwatch", "headlines", HEADLINE),
        ]
    )
