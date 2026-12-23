"""CAT-2 / SRCH-2 (review comment 12): the directory shows the search channels
THIS installation can use.

The search planner opens passage channels only in a ranked mode
(`bm25` / `bm25_rrf`, owner-token SQL). In the default no-token `legacy`
mode the directory must not advertise `passage`, and must state the
record-only limitation. Still zero upstream requests and no client.
"""

from __future__ import annotations

import json

import pytest
from fastmcp import Client

from mcp_zeeker import config
from mcp_zeeker.core.datasette_client import DatabaseSummary
from mcp_zeeker.core.search import declared_search_targets
from mcp_zeeker.server import mcp
from tests.perf.harness import FIXTURES, _load
from tests.test_directory_view import _call, _cursor, _ids, no_upstream_clients  # noqa: F401

pytestmark = pytest.mark.strict_fts_index

# Collections that DECLARE passage search, with the database they live in.
PASSAGE_COLLECTIONS = {"judgments": "zeeker-judgements", "commentary": "sglawwatch"}


async def _rows() -> dict[str, dict]:
    async with Client(mcp) as client:
        result = await _call(client, view="collections")
    assert not result.is_error
    return {r["id"]: r for r in result.structured_content["data"]}


def _record_only_line(row: dict) -> bool:
    return any("record search only" in s.lower() for s in row["limitations"])


async def test_legacy_mode_lists_record_only(monkeypatch, no_upstream_clients):  # noqa: F811
    monkeypatch.setattr(config, "SEARCH_RANKING", "legacy")
    rows = await _rows()
    for cid in PASSAGE_COLLECTIONS:
        assert rows[cid]["search_channels"] == ["record"], cid
        assert _record_only_line(rows[cid]), rows[cid]["limitations"]
        assert rows[cid]["operations"]["search"] == "all"


@pytest.mark.parametrize("ranking", ["bm25", "bm25_rrf"])
async def test_ranked_modes_list_passages(ranking, monkeypatch, no_upstream_clients):  # noqa: F811
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    rows = await _rows()
    for cid in PASSAGE_COLLECTIONS:
        assert rows[cid]["search_channels"] == ["record", "passage"], cid
        assert not _record_only_line(rows[cid]), rows[cid]["limitations"]


@pytest.mark.parametrize("ranking", ["legacy", "bm25", "bm25_rrf"])
async def test_directory_agrees_with_the_search_planner(
    ranking,
    monkeypatch,
    no_upstream_clients,  # noqa: F811
):
    """The directory's passage claim matches what the planner would dispatch
    against the captured upstream schema (fixture), in every mode."""
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    rows = await _rows()
    for cid, db in PASSAGE_COLLECTIONS.items():
        summary = DatabaseSummary.model_validate(
            _load(FIXTURES / "database_metadata" / f"{db}.json")
        )
        planned = {p.parent_table for p in declared_search_targets(db, summary).passages} & set(
            rows[cid]["tables"]
        )
        assert bool(planned) == ("passage" in rows[cid]["search_channels"]), (ranking, cid)


@pytest.mark.parametrize("ranking", ["legacy", "bm25_rrf"])
async def test_cursor_and_size_hold_in_every_mode(ranking, monkeypatch, no_upstream_clients):  # noqa: F811
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    seen: list[str] = []
    async with Client(mcp) as client:
        page = await _call(client, view="collections", limit=2)
        seen += _ids(page)
        while _cursor(page):
            page = await _call(client, view="collections", limit=2, cursor=_cursor(page))
            assert not page.is_error
            seen += _ids(page)
        full = await _call(client, view="collections")
    assert seen == sorted(seen) and len(seen) == 9
    size = len(json.dumps(full.structured_content["data"], separators=(",", ":")))
    assert size < 12000, size
