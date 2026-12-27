"""EVID-1 / SRCH-2 (second review, R04 — the search half): "Where no such
locator is available, recommend `retry_later` in the search fallback instead
of sending the user into a dead end."

INVARIANT. Search recommends `query_table` for a gap only when that read can
return a citable row: the table's declared citation locator is one of its
resolved public columns. Otherwise the gap's `next` is `retry_later`.

A row is cited through its declared locator. When that column is hidden or
missing upstream, no row of the table can be cited, so `query_table` cannot
serve one either. Search already skipped such a table before dispatch, but
the skip still said `next: "query_table"` — a follow-up that could not work.

Computed from the declaration and the resolved public columns alone (the
same inputs for a hidden and for a nonexistent locator), in every ranking
mode, for record and passage gaps, whatever closed the channel.
"""

from __future__ import annotations

import pytest

from mcp_zeeker import config
from mcp_zeeker.core.datasette_client import DatabaseSummary
from mcp_zeeker.core.search import resolve_plan
from mcp_zeeker.core.search_plan import Channel, build_search_plan
from tests.perf.catalog_upstream import CatalogUpstream, catalog_env, snapshot_payload
from tests.perf.harness import freeze_retrieved_at

pytestmark = pytest.mark.strict_fts_index

RANKINGS = ["legacy", "bm25", "bm25_rrf"]
HOW = ["hidden", "nonexistent"]
# (database, table, declared locator): one per locator column name in use.
TABLES = [
    ("pdpc", "guidance_by_topic", "page_url"),
    ("pdpc", "enforcement_decisions", "decision_url"),
    ("sglawwatch", "about_singapore_law", "item_url"),
    ("sglawwatch", "commentaries", "link"),
    ("sglawwatch", "headlines", "source_link"),
    ("sg-gov-newsrooms", "mlaw_news", "source_url"),
    ("zeeker-judgements", "judgments", "source_url"),
]
# Tables with a passage route (parent table → fragment table).
PASSAGE_TABLES = [
    ("pdpc", "enforcement_decisions", "decision_url"),
    ("sglawwatch", "about_singapore_law", "item_url"),
    ("zeeker-judgements", "judgments", "source_url"),
]


@pytest.fixture(autouse=True)
def _frozen(monkeypatch) -> None:
    freeze_retrieved_at(monkeypatch)


@pytest.fixture(params=RANKINGS)
def ranking(request, monkeypatch) -> str:
    monkeypatch.setattr(config, "SEARCH_RANKING", request.param)
    return request.param


def _take_away(monkeypatch, upstream: CatalogUpstream, how: str, db: str, table: str, column: str):
    """Make `column` not a public column of `db.table`: hidden by the
    operator (still upstream) or missing upstream altogether."""
    if how == "hidden":
        monkeypatch.setattr(
            config,
            "HIDDEN_COLUMNS",
            {**config.HIDDEN_COLUMNS, f"{db}.{table}": {column}},
        )
    else:
        upstream.drop_column(db, table, column)


async def _coverage(env, db: str) -> dict:
    # A second database keeps the search alive when every target of `db` is
    # skipped (a search in which nothing ran is an error, not a result).
    other = "sg-parliament" if db != "sg-parliament" else "pdpc"
    result = await env.client.call_tool(
        "search", {"query": "retention", "databases": [db, other], "include_coverage": True}
    )
    return result.structured_content["pagination"]["coverage"]


def _gaps(coverage: dict, table: str) -> dict[str, dict]:
    return {t["channel"]: t for t in coverage["targets"] if t["table"] == table}


# ---------------------------------------------------------------------------
# The reviewer's case, on every locator in use
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize(("db", "table", "locator"), TABLES)
async def test_no_approved_locator_recommends_retry_later(
    monkeypatch, ranking, how, db, table, locator
) -> None:
    """Invariant: `query_table` is recommended only when it can return a
    citable row. The locator is hidden or absent upstream: every gap of the
    table says `retry_later`, and nothing is dispatched for it."""
    up = CatalogUpstream()
    _take_away(monkeypatch, up, how, db, table, locator)
    async with catalog_env(up) as env:
        for _ in ("cold", "warm"):
            coverage = await _coverage(env, db)
            gaps = _gaps(coverage, table)
            assert gaps, "the table is still planned"
            for gap in gaps.values():
                assert gap["status"] == "skipped"
                assert gap["next"] == "retry_later", gap
        assert not [d for d in env.upstream.dispatched() if d[:2] == (db, table)]


@pytest.mark.parametrize(("db", "table", "locator"), TABLES)
async def test_hidden_and_nonexistent_locator_are_indistinguishable(
    monkeypatch, ranking, db, table, locator
) -> None:
    """The same coverage and the same upstream requests either way."""
    seen = []
    for how in HOW:
        with monkeypatch.context() as patch:
            up = CatalogUpstream()
            _take_away(patch, up, how, db, table, locator)
            async with catalog_env(up) as env:
                coverage = await _coverage(env, db)
                requests = [(s.kind, s.database, s.table) for s in env.upstream.seen]
        seen.append((coverage["targets"], coverage["query_status"], requests))
    assert seen[0] == seen[1]


# ---------------------------------------------------------------------------
# Siblings: whatever closed the channel, record and passage
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize(("db", "table", "locator"), TABLES)
async def test_index_missing_and_no_locator_recommends_retry_later(
    monkeypatch, ranking, how, db, table, locator
) -> None:
    """The other gap that used to offer `query_table`: the index is gone AND
    the locator is not public. Still a dead end, still `retry_later`."""
    up = CatalogUpstream()
    up.drop_index(db, table)
    _take_away(monkeypatch, up, how, db, table, locator)
    async with catalog_env(up) as env:
        gaps = _gaps(await _coverage(env, db), table)
    assert gaps["record"]["status"] == "skipped"
    assert gaps["record"]["next"] == "retry_later"


@pytest.mark.parametrize(("db", "table", "locator"), TABLES)
async def test_index_missing_with_an_approved_locator_still_recommends_query_table(
    ranking, db, table, locator
) -> None:
    """Control: with the locator public, the table really can be read and
    cited through `query_table`, and the gap keeps saying so."""
    up = CatalogUpstream()
    up.drop_index(db, table)
    async with catalog_env(up) as env:
        gaps = _gaps(await _coverage(env, db), table)
    assert (gaps["record"]["status"], gaps["record"]["reason"], gaps["record"]["next"]) == (
        "skipped",
        "index_missing",
        "query_table",
    )


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("ranked", ["bm25", "bm25_rrf"])
@pytest.mark.parametrize(("db", "table", "locator"), PASSAGE_TABLES)
async def test_passage_gap_follows_the_same_rule(
    monkeypatch, ranked, how, db, table, locator
) -> None:
    """A passage gap is reported under its public parent table, and the
    follow-up it offers is a read of that parent: same rule. Passage index
    gone → `query_table` while the parent's locator is public,
    `retry_later` once it is not."""
    monkeypatch.setattr(config, "SEARCH_RANKING", ranked)
    up = CatalogUpstream()
    up.drop_index(db, f"{table}_fragments")
    async with catalog_env(up) as env:
        gaps = _gaps(await _coverage(env, db), table)
    assert (gaps["passage"]["reason"], gaps["passage"]["next"]) == ("index_missing", "query_table")

    up = CatalogUpstream()
    up.drop_index(db, f"{table}_fragments")
    _take_away(monkeypatch, up, how, db, table, locator)
    async with catalog_env(up) as env:
        gaps = _gaps(await _coverage(env, db), table)
    assert gaps["passage"]["status"] == "skipped"
    assert gaps["passage"]["next"] == "retry_later"
    assert gaps["record"]["next"] == "retry_later"


async def test_another_column_going_missing_does_not_change_the_recommendation(
    monkeypatch, ranking
) -> None:
    """Only the LOCATOR decides. A different public column hidden, index
    gone: the table can still be read and cited → `query_table`."""
    up = CatalogUpstream()
    up.drop_index("pdpc", "guidance_by_topic")
    _take_away(monkeypatch, up, "hidden", "pdpc", "guidance_by_topic", "published_date")
    async with catalog_env(up) as env:
        gaps = _gaps(await _coverage(env, "pdpc"), "guidance_by_topic")
    assert gaps["record"]["next"] == "query_table"


async def test_table_without_a_declared_locator_keeps_its_recommendation(
    monkeypatch, ranking
) -> None:
    """A table that declares no locator has no citability precondition to
    fail: its gaps are unchanged (`query_table` when the index is missing)."""
    locators = dict(config.CITATION_LOCATOR_COLUMNS)
    del locators[("sglawwatch", "headlines")]
    monkeypatch.setattr(config, "CITATION_LOCATOR_COLUMNS", locators)
    up = CatalogUpstream()
    up.drop_index("sglawwatch", "headlines")
    async with catalog_env(up) as env:
        gaps = _gaps(await _coverage(env, "sglawwatch"), "headlines")
    assert gaps["record"]["next"] == "query_table"


async def test_structured_query_closed_never_recommends_query_table(monkeypatch, ranking) -> None:
    """The older half of the rule still holds: a table whose structured
    query is not open is never offered `query_table`, locator or not."""
    up = CatalogUpstream()
    up.drop_index("pdpc", "guidance_by_topic")
    up.hide_table("pdpc", "guidance_by_topic")
    async with catalog_env(up) as env:
        gaps = _gaps(await _coverage(env, "pdpc"), "guidance_by_topic")
    assert gaps["record"]["next"] == "retry_later"


# ---------------------------------------------------------------------------
# The resolver itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("db", "table", "locator"), TABLES)
def test_resolved_target_is_queryable_only_with_an_approved_locator(
    monkeypatch, db, table, locator
) -> None:
    """`ResolvedTarget.queryable` — the one input of the recommendation —
    read straight off the resolver, with and without the locator."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25_rrf")
    plan = build_search_plan(
        config.CATALOG,
        databases=[db],
        collections=None,
        allowed_databases=config.ALLOWED_DATABASES,
        passages=True,
        max_targets=config.SEARCH_MAX_PLAN_TARGETS,
        denylist=config.SEARCH_DENYLIST_PATTERNS,
    )
    payload = snapshot_payload(db)
    summary = DatabaseSummary.model_validate(payload)
    mine = [t for t in resolve_plan(plan, {db: summary}) if t.target.table == table]
    assert mine and all(t.queryable for t in mine)

    for t in payload["tables"]:
        if t["name"] == table:
            t["columns"] = [c for c in t["columns"] if c != locator]
    summary = DatabaseSummary.model_validate(payload)
    mine = [t for t in resolve_plan(plan, {db: summary}) if t.target.table == table]
    assert mine and not any(t.queryable for t in mine)
    assert {t.target.channel for t in mine} >= {Channel.RECORD}
    # Every other table of the database is untouched.
    others = [t for t in resolve_plan(plan, {db: summary}) if t.target.table != table]
    assert all(t.queryable for t in others)
