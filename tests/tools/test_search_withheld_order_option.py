"""Newsroom ordering is an operator option; BM25 is the default.

`SEARCH_WITHHELD_TABLE_ORDER` chooses how the ranked modes (`bm25`,
`bm25_rrf`) order a searchable table that declares withheld fields — today
the eight `sg-gov-newsrooms` feeds:

- `bm25` (default, also any unset or unrecognised value): the table is ranked
  by `bm25()` like every other table and serves its `_score`. This is the
  behaviour before the second review's R09 change. Its known cost: FTS5
  normalises by the token length of the whole indexed row, so the LENGTH of
  the withheld summary can move a hit.
- `date`: the R09 behaviour. Hits are ordered on approved metadata (public
  date, newest first), `bm25()` is not called and `_score` is null.

In both settings a query is matched against the title only, and `legacy`
ranking is untouched. The option changes only the order and the score.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from mcp_zeeker import config
from mcp_zeeker.core.fts_escape import escape_user_query
from mcp_zeeker.core.search import build_bm25_sql, resolve_preview_columns
from tests.core.evidence_fusion_scenarios import snapshot_row
from tests.perf.catalog_upstream import RECORD, CatalogUpstream, catalog_env
from tests.perf.harness import freeze_retrieved_at

pytestmark = pytest.mark.strict_fts_index

DB = "sg-gov-newsrooms"
FEEDS = {t.table for t in config.CATALOG.tables if t.database == DB and t.record_search is not None}
QUERY = escape_user_query("retention")


@pytest.fixture(autouse=True)
def _frozen(monkeypatch) -> None:
    freeze_retrieved_at(monkeypatch)


def _feed_sql(table: str = "mlaw_news") -> str:
    decl = config.CATALOG.table(DB, table)
    preview = resolve_preview_columns(DB, table, set(decl.fields))
    assert preview is not None
    sql, params = build_bm25_sql(
        DB, table, f"{table}_fts", ["title", "summary"], preview, QUERY, 20
    )
    assert params == {"search_query": QUERY}
    return sql


def _use_date_order(monkeypatch) -> None:
    monkeypatch.setattr(
        config, "SEARCH_METADATA_RANKED_TABLES", config.SEARCH_WITHHELD_FIELD_TABLES
    )


# ---------------------------------------------------------------------------
# The default
# ---------------------------------------------------------------------------


def test_bm25_is_the_default() -> None:
    assert config.SEARCH_WITHHELD_TABLE_ORDER == "bm25"
    assert config.SEARCH_METADATA_RANKED_TABLES == frozenset()


def test_the_tables_the_option_covers_are_the_withheld_declarations() -> None:
    """Derived from the catalog whatever the option says: the eight feeds."""
    assert len(FEEDS) == 8
    assert config.SEARCH_WITHHELD_FIELD_TABLES == {f"{DB}.{t}" for t in FEEDS}
    assert all(config.CATALOG.table(DB, t).withheld_fields for t in FEEDS)


@pytest.mark.parametrize("table", sorted(FEEDS))
def test_default_ranks_every_feed_by_bm25_on_a_title_only_match(table: str) -> None:
    sql = _feed_sql(table)
    assert "bm25(" in sql and "NULL AS _score" not in sql
    assert "_ranked._score AS _score" in sql
    assert sql.count(f'"{table}_fts"."title" MATCH :search_query') == sql.count(" MATCH ") == 1


@pytest.mark.parametrize("table", sorted(FEEDS))
def test_date_order_computes_no_bm25(monkeypatch, table: str) -> None:
    _use_date_order(monkeypatch)
    sql = _feed_sql(table)
    assert "bm25(" not in sql and "NULL AS _score" in sql
    assert sql.count(f'"{table}_fts"."title" MATCH :search_query') == sql.count(" MATCH ") == 1


def test_the_option_does_not_touch_other_tables(monkeypatch) -> None:
    def other_sql() -> str:
        key = "pdpc.guidance_by_topic"
        columns = set(config.CATALOG.table("pdpc", "guidance_by_topic").fields)
        preview = resolve_preview_columns("pdpc", "guidance_by_topic", columns)
        sql, _ = build_bm25_sql(
            "pdpc",
            "guidance_by_topic",
            "guidance_by_topic_fts",
            list(config.SEARCH_BM25_WEIGHTS[key]),
            preview,
            QUERY,
            20,
        )
        return sql

    default = other_sql()
    _use_date_order(monkeypatch)
    assert other_sql() == default and "bm25(" in default


# ---------------------------------------------------------------------------
# The environment variable
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,order,tables",
    [
        (None, "bm25", 0),
        ("", "bm25", 0),
        ("bm25", "bm25", 0),
        ("BM25", "bm25", 0),
        ("date", "date", 8),
        (" Date ", "date", 8),
        ("newest", "bm25", 0),
        ("1", "bm25", 0),
        ("on", "bm25", 0),
    ],
)
def test_env_values(raw, order, tables) -> None:
    env = {k: v for k, v in os.environ.items() if k != "SEARCH_WITHHELD_TABLE_ORDER"}
    if raw is not None:
        env["SEARCH_WITHHELD_TABLE_ORDER"] = raw
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "from mcp_zeeker import config; "
            "print(config.SEARCH_WITHHELD_TABLE_ORDER, len(config.SEARCH_METADATA_RANKED_TABLES), "
            "len(config.SEARCH_WITHHELD_FIELD_TABLES))",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.split() == [order, str(tables), "8"]


# ---------------------------------------------------------------------------
# Through the tool
# ---------------------------------------------------------------------------


class _Recording(CatalogUpstream):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.requests: list = []

    async def __call__(self, request):
        self.requests.append(request)
        return await super().__call__(request)

    def search_requests(self, table: str) -> list:
        return [
            r
            for r, s in zip(self.requests, self.seen, strict=True)
            if s.kind == RECORD and s.table == table
        ]


async def _search(monkeypatch, ranking: str) -> tuple[list[dict], _Recording]:
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    up = _Recording(rows=0)
    for table in FEEDS:
        up.set_rows(DB, table, RECORD, [snapshot_row(DB, table, i) for i in range(3)])
    async with catalog_env(up) as env:
        result = await env.client.call_tool(
            "search", {"query": "retention", "databases": [DB], "limit": 50}
        )
    assert result.structured_content["pagination"]["failed_tables"] == 0
    return result.structured_content["data"], up


@pytest.mark.parametrize("ranking", ["bm25", "bm25_rrf"])
async def test_default_serves_a_score_and_asks_for_bm25(monkeypatch, ranking: str) -> None:
    rows, up = await _search(monkeypatch, ranking)
    assert {r["table"] for r in rows} == FEEDS
    assert all(isinstance(r["_score"], int | float) for r in rows)
    for table in FEEDS:
        (request,) = up.search_requests(table)
        sql = request.url.params["sql"]
        assert "bm25(" in sql and "NULL AS _score" not in sql
        assert f'"{table}_fts"."title" MATCH :search_query' in sql


@pytest.mark.parametrize("ranking", ["bm25", "bm25_rrf"])
async def test_date_order_serves_no_score_and_asks_for_no_bm25(monkeypatch, ranking: str) -> None:
    _use_date_order(monkeypatch)
    rows, up = await _search(monkeypatch, ranking)
    assert {r["table"] for r in rows} == FEEDS
    assert all(r["_score"] is None for r in rows)
    for table in FEEDS:
        (request,) = up.search_requests(table)
        assert "bm25(" not in request.url.params["sql"]


@pytest.mark.parametrize("date_order", [False, True])
async def test_legacy_ranking_is_the_same_under_both_settings(monkeypatch, date_order) -> None:
    if date_order:
        _use_date_order(monkeypatch)
    rows, up = await _search(monkeypatch, "legacy")
    assert all(r["_score"] is None for r in rows)
    for table in FEEDS:
        (request,) = up.search_requests(table)
        params = request.url.params
        assert "sql" not in params
        assert sorted(set(params.keys())) == ["_col", "_search_title", "_shape", "_size"]


@pytest.mark.parametrize("ranking", ["legacy", "bm25", "bm25_rrf"])
@pytest.mark.parametrize("date_order", [False, True])
async def test_no_withheld_column_is_requested_or_served(monkeypatch, ranking, date_order) -> None:
    """Whatever the option, no withheld column is selected and no withheld
    value is in a row (the row's `summary` slot stays null). Only the effect
    of the summary's length on the order differs."""
    if date_order:
        _use_date_order(monkeypatch)
    rows, up = await _search(monkeypatch, ranking)
    for table in FEEDS:
        withheld = set(config.CATALOG.table(DB, table).withheld_fields)
        for request in up.search_requests(table):
            params = request.url.params
            assert not withheld & set(params.get_list("_col"))
            for column in withheld:
                assert f'"{column}"' not in params.get("sql", "")
    assert rows
    for row in rows:
        for column in config.CATALOG.table(DB, row["table"]).withheld_fields:
            assert row.get(column) is None
        assert row["match_context"] is None
