"""CAT-2 / SRCH-2 (second review, maintainability): one passage-mode rule.

INVARIANT. Whether passage search can run is decided in exactly one place,
`config.passage_search_enabled()`; the collection directory, the search plan,
target resolution, the table-list adapter and the index warmer all ask it.

`core/search.py` used to repeat the rule inline (`SEARCH_RANKING != "legacy"`)
in three places, so the directory and the planner agreed only by coincidence.
Each test flips the ONE function and leaves `SEARCH_RANKING` alone: every
consumer must follow the function, not the mode string.
"""

from __future__ import annotations

import pytest

from mcp_zeeker import config
from mcp_zeeker.core.datasette_client import DatabaseSummary
from mcp_zeeker.core.search import (
    FragmentSource,
    declared_search_targets,
    fan_out_search,
    fragment_sources_for,
)
from tests.perf.catalog_upstream import PASSAGE, CatalogUpstream, catalog_env, snapshot_payload

pytestmark = pytest.mark.strict_fts_index

DB = "zeeker-judgements"


def _summary() -> DatabaseSummary:
    return DatabaseSummary.model_validate(snapshot_payload(DB))


@pytest.fixture(params=[("bm25_rrf", False), ("bm25", False), ("legacy", True)])
def flipped(request, monkeypatch) -> bool:
    """`SEARCH_RANKING` says one thing, the rule says the opposite."""
    ranking, enabled = request.param
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    monkeypatch.setattr(config, "passage_search_enabled", lambda: enabled)
    return enabled


def test_the_rule_itself(monkeypatch) -> None:
    for ranking, expected in (("legacy", False), ("bm25", True), ("bm25_rrf", True)):
        monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
        assert config.passage_search_enabled() is expected


def test_target_resolution_follows_the_rule(flipped) -> None:
    targets = declared_search_targets(DB, _summary())
    assert bool(targets.passages) is flipped
    # The record target carries a parent key only while its passage channel is open.
    judgments = next(r for r in targets.records if r.table == "judgments")
    assert (judgments.parent_key is not None) is flipped


async def test_fragment_discovery_follows_the_rule(flipped) -> None:
    sources = await fragment_sources_for(DB, summary=_summary())
    assert bool(sources) is flipped


async def test_index_warmer_follows_the_rule(flipped) -> None:
    from mcp_zeeker.core.fts_warmer import select_warm_targets

    tables, fragments = await select_warm_targets(DB, _summary())
    assert tables
    assert bool(fragments) is flipped


async def test_table_list_adapter_follows_the_rule(flipped, monkeypatch) -> None:
    """`fan_out_search` dispatches a passage source it is handed only when
    the rule allows it. (With the rule on in `legacy` the record dispatch
    stays on the table API: the SQL-path switch is a different rule.)"""
    source = FragmentSource(
        fragment_table="judgments_fragments",
        fragment_fts="judgments_fragments_fts",
        fragment_fts_columns=["content_text"],
        parent_table="judgments",
        parent_link="judgment_id",
        parent_key="id",
        preview={"title": "case_name", "date": None, "summary": None, "url": "source_url"},
    )
    upstream = CatalogUpstream()
    async with catalog_env(upstream):
        upstream.reset_records()
        await fan_out_search('"contract"', [], 5, None, [(DB, source)])
    assert ((DB, "judgments", PASSAGE) in upstream.dispatched()) is flipped
