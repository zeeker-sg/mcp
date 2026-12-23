"""PUB-1 / EVID-1 (second review, R09): "Keep withheld newsroom text out of
ranking decisions."

INVARIANT. For a table that declares `withheld_fields`, no withheld column's
content, length or presence can move a search hit or change a score a caller
sees. In the ranked modes (`bm25`, `bm25_rrf`) the order and the scores are
a function of the table's approved (public) columns and the query only — not
even of the stored row order. In `legacy` the server asks for no ranking and
serves no score: the table API returns the title matches in the table's own
order, which is upstream's to choose (today its default sort, the release
date) and is not controlled here.

The eight `sg-gov-newsrooms` feeds match on the title only, but their ranked
SQL still ordered the matches by `bm25()`, and FTS5 normalises that score by
the token length of the WHOLE indexed row. The index covers the withheld
`summary`, so swapping two summaries' lengths (1 and 100 tokens) reversed two
otherwise identical title matches — in the order and in `_score`.

With the operator option `SEARCH_WITHHELD_TABLE_ORDER=date` (the default is
`bm25`, which keeps the behaviour above; see
tests/tools/test_search_withheld_order_option.py) such a table is ranked on
approved metadata: newest first by its public
date column, then by the remaining public columns of the row. `bm25()` is not
called for it, `_score` is null, and `bm25_rrf` scores it by that position.
The rule is keyed on the declaration (`withheld_fields`), so a table that
gains a withheld field is covered without a second switch.

The first half of this file runs the production SQL on a real SQLite FTS5
index (the fact and the fix); the second half goes through the tool.
"""

from __future__ import annotations

import sqlite3

import pytest

from mcp_zeeker import config
from mcp_zeeker.core.fts_escape import escape_user_query
from mcp_zeeker.core.search import build_bm25_sql, resolve_preview_columns
from tests.core.evidence_fusion_scenarios import snapshot_row
from tests.perf.catalog_upstream import RECORD, CatalogUpstream, catalog_env
from tests.perf.harness import freeze_retrieved_at

pytestmark = pytest.mark.strict_fts_index

DB = "sg-gov-newsrooms"
FEEDS = (
    "acra_news",
    "agc_news",
    "ccs_news",
    "ipos_news",
    "judiciary_news",
    "mlaw_news",
    "mom_news",
    "pdpc_news",
)
RANKED = ["bm25", "bm25_rrf"]
RANKINGS = ["legacy", *RANKED]
RRF_K = 60
SHORT = "w"
LONG = " ".join(["w"] * 100)
QUERY = escape_user_query("retention")


@pytest.fixture(autouse=True)
def _frozen(monkeypatch) -> None:
    freeze_retrieved_at(monkeypatch)


@pytest.fixture(autouse=True)
def _date_order(monkeypatch) -> None:
    """Everything in this file describes `SEARCH_WITHHELD_TABLE_ORDER=date`.
    The default is `bm25` (tests/tools/test_search_withheld_order_option.py)."""
    monkeypatch.setattr(
        config, "SEARCH_METADATA_RANKED_TABLES", config.SEARCH_WITHHELD_FIELD_TABLES
    )


# ---------------------------------------------------------------------------
# Real FTS5: the reviewer's fixture shape (title + summary index)
# ---------------------------------------------------------------------------

_COLUMNS = (
    "id",
    "source_url",
    "category",
    "title",
    "published_date",
    "content_text",
    "summary",
    "created_at",
)


def _release(key: int, **values) -> dict:
    row = {
        "id": key,
        "source_url": f"https://x.test/{key}",
        "category": "press",
        "title": "Retention policy release",
        "published_date": "2026-01-05",
        "content_text": "body",
        "summary": SHORT,
        "created_at": "t",
    }
    row.update(values)
    return row


def _db(rows: list[dict], *, drop: tuple[str, ...] = ()) -> sqlite3.Connection:
    """An `mlaw_news` table with the reviewed index (title + summary), a few
    filler rows so the average row length is stable, and `rows` inserted in
    the order given (their `id` is the rowid)."""
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    columns = [c for c in _COLUMNS if c not in drop]
    typed = ", ".join(f"{c} {'INTEGER PRIMARY KEY' if c == 'id' else 'TEXT'}" for c in columns)
    con.executescript(
        f"""
        CREATE TABLE mlaw_news({typed});
        CREATE VIRTUAL TABLE mlaw_news_fts USING fts5(
            title, summary, content='mlaw_news', content_rowid='id');
        """
    )
    filler = [
        _release(900 + i, title=f"Unrelated item {i}", summary=" ".join(["filler"] * 20))
        for i in range(25)
    ]
    for row in [*rows, *filler]:
        con.execute(
            f"INSERT INTO mlaw_news({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",  # noqa: S608
            [row[c] for c in columns],
        )
    con.execute(
        "INSERT INTO mlaw_news_fts(rowid, title, summary) SELECT id, title, summary FROM mlaw_news"
    )
    return con


def _sql(*, available: set[str] | None = None, limit: int = 20) -> tuple[str, dict]:
    decl = config.CATALOG.table(DB, "mlaw_news")
    preview = resolve_preview_columns(DB, "mlaw_news", available or set(decl.fields))
    assert preview is not None
    return build_bm25_sql(
        DB, "mlaw_news", "mlaw_news_fts", ["title", "summary"], preview, QUERY, limit
    )


def _served(rows: list[dict], **sql_kwargs) -> list[tuple]:
    """What the production SQL returns for `rows`: (url, score) in order."""
    sql, params = _sql(**sql_kwargs)
    found = _db(rows).execute(sql, params).fetchall()
    return [(r["source_url"], r["_score"]) for r in found]


def test_fact_bm25_depends_on_the_withheld_summary_length() -> None:
    """The fact the finding rests on, on this SQLite: with a column-qualified
    title MATCH — and even with a zero weight on the summary — `bm25()`
    still moves with the length of the summary. So no choice of weights
    rescues it; the score itself has to go."""
    for weights in ("10.0, 5.0", "10.0, 0.0", "1.0, 0.0"):
        orders = []
        for first, second in ((SHORT, LONG), (LONG, SHORT)):
            con = _db([_release(1, summary=first), _release(2, summary=second)])
            hits = con.execute(
                f"SELECT rowid, bm25(mlaw_news_fts, {weights}) AS s FROM mlaw_news_fts "  # noqa: S608
                "WHERE mlaw_news_fts.title MATCH ? ORDER BY s ASC",
                (QUERY,),
            ).fetchall()
            orders.append([h["rowid"] for h in hits])
        assert orders[0] != orders[1], weights


def test_swapping_withheld_summary_lengths_does_not_change_the_order() -> None:
    """Invariant: the order and the score are a function of public columns
    and the query only. The reviewer's case: two title matches, summaries of
    1 and 100 tokens, then swapped — same order, same scores."""
    one = _served([_release(1, summary=SHORT), _release(2, summary=LONG)])
    other = _served([_release(1, summary=LONG), _release(2, summary=SHORT)])
    assert one == other
    assert [url for url, _ in one] == ["https://x.test/1", "https://x.test/2"]
    assert all(score is None for _, score in one)


@pytest.mark.parametrize(
    "change",
    [
        {"summary": LONG},
        {"summary": "retention retention retention retention"},  # the query word, withheld
        {"summary": ""},
        {"summary": None},
        {"content_text": LONG},
        {"content_text": None},
        {"created_at": "2031-01-01"},  # not a public field of the feed
    ],
    ids=[
        "summary_long",
        "summary_repeats_the_query",
        "summary_empty",
        "summary_null",
        "body_long",
        "body_null",
        "non_public_timestamp",
    ],
)
@pytest.mark.parametrize("which", [1, 2, 3])
def test_no_withheld_or_non_public_value_moves_a_hit(change: dict, which: int) -> None:
    """Siblings of the swap: changing any non-public value of any one row —
    longer, shorter, empty, null, stuffed with the query word — leaves the
    order and the scores exactly as they were."""
    rows = [
        _release(1, published_date="2026-01-03"),
        _release(2, published_date="2026-01-05"),
        _release(3, published_date="2026-01-04"),
    ]
    changed = [dict(r, **change) if r["id"] == which else r for r in rows]
    assert _served(changed) == _served(rows)


def test_upstream_row_order_does_not_move_a_hit() -> None:
    """Nor does the order the rows were stored in (their rowid): the same
    releases inserted in reverse come back in the same order."""
    rows = [
        _release(1, published_date="2026-01-03", title="Retention policy B"),
        _release(2, published_date="2026-01-03", title="Retention policy A"),
        _release(3, published_date="2026-01-04", title="Retention policy C"),
    ]
    renumbered = [dict(r, id=10 - r["id"]) for r in reversed(rows)]
    assert _served(rows) == _served(renumbered)
    assert [url for url, _ in _served(rows)] == [
        "https://x.test/3",  # newest
        "https://x.test/2",  # same day: title A before title B
        "https://x.test/1",
    ]


def test_rows_equal_in_every_public_column_are_served_identically() -> None:
    """Two releases identical in every public column differ only in withheld
    text: whatever order SQLite picks, the caller sees the same two rows, so
    the withheld text is not observable through the order."""
    sql, params = _sql()
    outputs = []
    for first, second in ((SHORT, LONG), (LONG, SHORT)):
        rows = [
            _release(1, summary=first, source_url="https://x.test/same"),
            _release(2, summary=second, source_url="https://x.test/same"),
        ]
        found = _db(rows).execute(sql, params).fetchall()
        outputs.append([tuple(r) for r in found])
    assert outputs[0] == outputs[1]
    assert len(outputs[0]) == 2


def test_order_is_newest_first_then_public_columns_and_undated_last() -> None:
    """What the order IS: the public date, newest first; a release without a
    date after every dated one; then title, then URL."""
    rows = [
        _release(1, published_date=None, title="Retention undated"),
        _release(2, published_date="2025-12-31"),
        _release(3, published_date="2026-02-01", title="Retention policy Z"),
        _release(4, published_date="2026-02-01", title="Retention policy A"),
        _release(
            5,
            published_date="2026-02-01",
            title="Retention policy A",
            source_url="https://x.test/0",
        ),
        _release(6, published_date=""),
    ]
    assert [url for url, _ in _served(rows)] == [
        "https://x.test/0",
        "https://x.test/4",
        "https://x.test/3",
        "https://x.test/2",
        "https://x.test/6",
        "https://x.test/1",
    ]


def test_limit_keeps_the_newest_and_the_total_is_the_title_match_count() -> None:
    """The limit is applied AFTER the metadata order, and `_total` is still
    the number of title matches — a summary-only match is not counted."""
    rows = [_release(i, published_date=f"2026-01-{i:02d}") for i in range(1, 8)]
    rows.append(_release(50, title="Unrelated", summary="retention retention"))
    sql, params = _sql(limit=3)
    found = _db(rows).execute(sql, params).fetchall()
    assert [r["source_url"] for r in found] == [f"https://x.test/{i}" for i in (7, 6, 5)]
    assert [r["_total"] for r in found] == [7, 7, 7]


def test_date_column_not_public_orders_by_the_other_public_columns() -> None:
    """The date column missing upstream (or hidden): the query does not name
    it and the order falls back to the remaining public columns."""
    decl = config.CATALOG.table(DB, "mlaw_news")
    available = set(decl.fields) - {"published_date"}
    sql, params = _sql(available=available)
    assert "published_date" not in sql
    rows = [
        _release(1, title="Retention policy B"),
        _release(2, title="Retention policy A", summary=LONG),
    ]
    found = _db(rows, drop=("published_date",)).execute(sql, params).fetchall()
    assert [r["source_url"] for r in found] == ["https://x.test/2", "https://x.test/1"]
    assert [r["_score"] for r in found] == [None, None]


def test_the_query_names_no_withheld_column_and_computes_no_bm25() -> None:
    """The request itself: no `bm25(` (nothing derived from the whole indexed
    row), no withheld column, the caller's query only as the bound
    parameter, and only public columns in the order."""
    sql, params = _sql()
    assert "bm25(" not in sql
    assert "summary" not in sql and "content_text" not in sql
    assert "retention" not in sql and params == {"search_query": QUERY}
    assert sql.count('"mlaw_news_fts"."title" MATCH :search_query') == sql.count(" MATCH ") == 1
    assert "NULL AS _score" in sql


# ---------------------------------------------------------------------------
# The rule is the declaration
# ---------------------------------------------------------------------------


def test_rule_is_keyed_on_the_withheld_declaration() -> None:
    """Every searchable table that declares withheld fields — today the
    eight newsroom feeds — and no other."""
    declared = {
        t.key
        for t in config.CATALOG.tables
        if t.operations and t.record_search is not None and t.withheld_fields
    }
    assert declared == config.SEARCH_WITHHELD_FIELD_TABLES == {f"{DB}.{t}" for t in FEEDS}
    assert config.SEARCH_METADATA_RANKED_TABLES == declared  # this file runs under `date`


def test_no_table_with_withheld_fields_has_a_passage_route() -> None:
    """The limit of this rule, pinned: it covers the RECORD channel. Passage
    hits are ranked by bm25 over passage text, so a table that declared
    withheld fields AND a passage route would need its own decision — none
    does today, and this fails the day one is added."""
    both = [
        t.key
        for t in config.CATALOG.tables
        if t.operations and t.withheld_fields and t.passage_search is not None
    ]
    assert both == []


def test_other_tables_keep_bm25() -> None:
    """Control: a table with no withheld field is still ranked by bm25."""
    key = "pdpc.guidance_by_topic"
    assert key not in config.SEARCH_METADATA_RANKED_TABLES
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
    assert "bm25(" in sql and "_ranked._score AS _score" in sql


def test_a_table_that_gains_a_withheld_field_is_ranked_on_metadata(monkeypatch) -> None:
    """Fail closed: the switch is the set derived from the declarations, so
    adding a table to it is all it takes — no second place to forget."""
    key = "pdpc.guidance_by_topic"
    monkeypatch.setattr(
        config, "SEARCH_METADATA_RANKED_TABLES", config.SEARCH_METADATA_RANKED_TABLES | {key}
    )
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
    assert "bm25(" not in sql and "NULL AS _score" in sql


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


def _feed_rows(table: str, n: int) -> list[dict]:
    return [snapshot_row(DB, table, i) for i in range(n)]


@pytest.mark.parametrize("ranking", RANKINGS)
async def test_no_upstream_score_is_served_for_a_withheld_table(monkeypatch, ranking) -> None:
    """The fake upstream answers every SQL request with a bm25-like `_score`
    whatever was selected. For a newsroom feed that number is never served
    (`_score` null in every mode); a table without withheld fields, in the
    same search, still shows its score in the ranked modes."""
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    up = _Recording(rows=0)
    for table in FEEDS:
        up.set_rows(DB, table, RECORD, _feed_rows(table, 3))
    up.set_rows("pdpc", "guidance_by_topic", RECORD, [snapshot_row("pdpc", "guidance_by_topic", 0)])
    async with catalog_env(up) as env:
        for _ in ("cold", "warm"):
            result = await env.client.call_tool(
                "search", {"query": "retention", "databases": [DB, "pdpc"], "limit": 50}
            )
            rows = result.structured_content["data"]
            feed_rows = [r for r in rows if r["database"] == DB]
            assert {r["table"] for r in feed_rows} == set(FEEDS)
            assert all(r["_score"] is None for r in feed_rows)
            (guidance,) = [r for r in rows if r["table"] == "guidance_by_topic"]
            assert (guidance["_score"] is None) is (ranking == "legacy")
            assert result.structured_content["pagination"]["failed_tables"] == 0


async def test_rrf_scores_a_withheld_table_by_its_metadata_position(monkeypatch) -> None:
    """`_fused_score` is the only score a caller sees for a feed in
    `bm25_rrf`: it is the row's position in its own (metadata-ordered) list,
    1/(k + rank), and nothing else."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25_rrf")
    up = _Recording(rows=0)
    up.set_rows(DB, "mlaw_news", RECORD, _feed_rows("mlaw_news", 3))
    async with catalog_env(up) as env:
        result = await env.client.call_tool(
            "search", {"query": "retention", "databases": [DB], "limit": 50}
        )
    rows = [r for r in result.structured_content["data"] if r["table"] == "mlaw_news"]
    assert [r["_fused_score"] for r in rows] == [1 / (RRF_K + rank) for rank in (1, 2, 3)]
    assert all(r["_score"] is None for r in rows)


@pytest.mark.parametrize("ranking", RANKED)
async def test_ranked_requests_for_every_feed_compute_no_bm25(monkeypatch, ranking) -> None:
    """Every feed, both ranked modes, cold and warm: the request sent
    upstream contains no `bm25(` and no withheld column, while another
    table's request in the same search still ranks by bm25."""
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    up = _Recording(rows=1)
    async with catalog_env(up) as env:
        for _ in ("cold", "warm"):
            await env.client.call_tool("search", {"query": "retention", "databases": [DB, "pdpc"]})
    for table in FEEDS:
        requests = up.search_requests(table)
        assert len(requests) == 2
        for request in requests:
            sql = request.url.params["sql"]
            assert "bm25(" not in sql and "NULL AS _score" in sql
            assert "summary" not in sql and "content_text" not in sql
            assert " DESC" in sql and '"published_date"' in sql
    for request in up.search_requests("guidance_by_topic"):
        assert "bm25(" in request.url.params["sql"]


async def test_legacy_request_asks_for_no_ranking_and_no_withheld_column(monkeypatch) -> None:
    """`legacy` never ranked by the index: the table API returns the title
    matches in the table's own order. The request names only public columns
    and no sort — unchanged from the base."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "legacy")
    up = _Recording(rows=1)
    async with catalog_env(up) as env:
        await env.client.call_tool("search", {"query": "retention", "databases": [DB]})
    for table in FEEDS:
        (request,) = up.search_requests(table)
        params = request.url.params
        public = set(config.CATALOG.table(DB, table).fields)
        assert set(params.get_list("_col")) <= public
        assert "sql" not in params
        assert not [k for k in params if k.startswith("_sort")]
        assert sorted(set(params.keys())) == ["_col", "_search_title", "_shape", "_size"]


async def test_index_warmer_sends_the_same_metadata_ranked_query(monkeypatch) -> None:
    """The warmer reuses the builder: it never asks upstream for a bm25 of a
    newsroom row either."""
    from mcp_zeeker.core.fts_warmer import FtsWarmer

    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25_rrf")
    up = _Recording(rows=1)
    async with catalog_env(up):
        outcome = await FtsWarmer().warm_once()
    for table in FEEDS:
        assert outcome[f"{DB}.{table}"] == "ok"
        (request,) = up.search_requests(table)
        assert "bm25(" not in request.url.params["sql"]
