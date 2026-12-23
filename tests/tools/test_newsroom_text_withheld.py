"""EVID-1 (review comment 3): "If terms conflict or remain unknown, withhold
disputed text and avoid claiming permissive rights. Test both cold and warm
metadata paths."

The eight `sg-gov-newsrooms` feeds carry conflicting licence metadata. Their
`summary` and `content_text` are therefore not public on ANY route until a
data steward approves them:

- not in `fetch`, not selectable, sortable or filterable in `query_table`,
  not listed by `describe_table`, not in search previews or snippets;
- a request naming them behaves exactly like one naming a nonexistent column
  (same error, same upstream requests);
- search never MATCHES on them: the record index covers `title` and
  `summary`, so matching is restricted to `title` — `_search_title=` on the
  table API (legacy) and a column-qualified `MATCH` on the SQL paths.

Titles, dates, categories and source links stay public.
"""

from __future__ import annotations

import copy
import sqlite3

import pytest

from mcp_zeeker import config
from mcp_zeeker.core.catalog import Operation
from mcp_zeeker.core.fts_escape import escape_user_query
from mcp_zeeker.core.search import build_bm25_sql, resolve_preview_columns
from tests.core.evidence_fusion_scenarios import snapshot_row
from tests.perf.catalog_upstream import RECORD, catalog_env
from tests.perf.harness import freeze_retrieved_at
from tests.tools.test_search_evidence import FilteringUpstream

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
WITHHELD = ("summary", "content_text")
RANKINGS = ["legacy", "bm25", "bm25_rrf"]
SUMMARY_CANARY = "SUMMARYCANARY7f3a"
BODY_CANARY = "BODYCANARY7f3a"
MISSING = "zz_no_such_column_q7"


@pytest.fixture(autouse=True)
def _frozen(monkeypatch) -> None:
    freeze_retrieved_at(monkeypatch)


def _rows(table: str, n: int = 2) -> list[dict]:
    return [
        snapshot_row(
            DB, table, i, summary=f"{SUMMARY_CANARY} {i}", content_text=f"{BODY_CANARY} {i}"
        )
        for i in range(n)
    ]


def _upstream(table: str) -> FilteringUpstream:
    up = FilteringUpstream(rows=0)
    up.set_rows(DB, table, RECORD, _rows(table))
    return up


def _requests(up) -> list[tuple]:
    return [(s.kind, s.database, s.table) for s in up.seen]


def _clean(text: str) -> None:
    assert SUMMARY_CANARY not in text and BODY_CANARY not in text


def _error_text(result) -> str:
    assert result.is_error, "expected an error"
    return result.content[0].text.split(" [request_id:")[0]


# ---------------------------------------------------------------------------
# The declarations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("table", FEEDS)
def test_newsroom_text_is_declared_withheld_not_public(table: str) -> None:
    decl = config.CATALOG.table(DB, table)
    assert decl is not None
    for column in WITHHELD:
        assert column not in decl.fields
        assert column not in decl.light
        assert column in decl.withheld_fields
    # Titles, dates, categories and source links stay.
    assert {"title", "published_date", "source_url"} <= set(decl.fields)
    assert ("content_type" if table == "judiciary_news" else "category") in decl.fields
    # Search stays declared, with matching confined to the approved field:
    # the index may hold `summary` (it does upstream) but is never matched on it.
    assert decl.record_search is not None
    assert decl.record_search.fields == ("title", "summary")
    assert decl.record_search.match_fields == ("title",)
    assert decl.record_search.snippet is False
    assert config.SEARCH_MATCH_COLUMNS[f"{DB}.{table}"] == "title"
    assert "summary" not in decl.description.lower()
    assert config.CATALOG.problems() == []


def test_only_the_newsroom_feeds_restrict_matching() -> None:
    assert set(config.SEARCH_MATCH_COLUMNS) == {f"{DB}.{t}" for t in FEEDS}
    for t in config.CATALOG.tables:
        if t.database != DB:
            assert t.withheld_fields == ()
            assert t.record_search is None or t.record_search.match_fields == ()


def test_catalog_rejects_unsafe_matching_declarations() -> None:
    """An index field that is withheld must be excluded from matching by an
    explicit declaration, and a withheld field can never be a match field."""
    import dataclasses

    decl = config.CATALOG.table(DB, "mlaw_news")

    def problems_with(**search_changes) -> list[str]:
        changed = dataclasses.replace(
            decl, record_search=dataclasses.replace(decl.record_search, **search_changes)
        )
        tables = tuple(changed if t.key == decl.key else t for t in config.CATALOG.tables)
        return dataclasses.replace(config.CATALOG, tables=tables).problems()

    assert problems_with() == []
    # Withheld index field, matching not restricted.
    assert any("withheld" in p for p in problems_with(match_fields=()))
    # A withheld field named as a match field.
    assert any("withheld" in p for p in problems_with(match_fields=("summary",)))
    assert any("match" in p for p in problems_with(match_fields=("title", "summary")))
    # A match field that is not an index field.
    assert any("match" in p for p in problems_with(match_fields=("category",)))
    # A field both public and withheld.
    clash = dataclasses.replace(decl, withheld_fields=("summary", "content_text", "title"))
    tables = tuple(clash if t.key == decl.key else t for t in config.CATALOG.tables)
    assert any(
        "withheld" in p for p in dataclasses.replace(config.CATALOG, tables=tables).problems()
    )


def test_both_declarations_are_part_of_the_pinned_fingerprint() -> None:
    """Dropping the title restriction, or un-withholding the text, changes the
    catalog fingerprint — so neither can happen without a reviewed revision
    bump and a new pin (tests/fixtures/catalog/revision_pins.json)."""
    import dataclasses

    decl = config.CATALOG.table(DB, "mlaw_news")

    def fingerprint_with(changed) -> str:
        tables = tuple(changed if t.key == decl.key else t for t in config.CATALOG.tables)
        return dataclasses.replace(config.CATALOG, tables=tables).fingerprint()

    pinned = config.CATALOG.fingerprint()
    unrestricted = dataclasses.replace(
        decl, record_search=dataclasses.replace(decl.record_search, match_fields=())
    )
    assert fingerprint_with(unrestricted) != pinned
    assert fingerprint_with(dataclasses.replace(decl, withheld_fields=())) != pinned
    assert fingerprint_with(decl) == pinned


def test_reviewed_snapshot_reports_no_drift_for_the_feeds() -> None:
    """The withheld columns are known to the catalog: against the reviewed
    schema snapshot (offline) the drift check reports nothing for the eight
    feeds — no undeclared column, no unconfined or missing index."""
    from mcp_zeeker.core.catalog import compute_drift
    from mcp_zeeker.core.config_lookup import hidden_columns_for
    from tests.perf.catalog_upstream import CatalogUpstream

    tables = CatalogUpstream().schema[DB]["tables"]
    for table in FEEDS:
        observed = next(t for t in tables if t["name"] == table)["columns"]
        assert set(WITHHELD) <= set(observed), "the snapshot does carry the text columns"
        assert set(WITHHELD) <= hidden_columns_for(DB, table)
    drift = compute_drift(config.CATALOG, DB, tables, hidden_columns_for)
    assert drift.undeclared_columns == ()
    assert drift.unconfined_indexes == ()
    assert drift.missing_columns == () and drift.missing_indexes == ()
    assert drift.missing_tables == ()


# ---------------------------------------------------------------------------
# fetch, query_table, describe_table — cold and warm
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("table", FEEDS)
async def test_fetch_never_returns_newsroom_text_cold_or_warm(table: str) -> None:
    up = _upstream(table)
    url = _rows(table)[0]["source_url"]
    async with catalog_env(up) as env:
        for _ in ("cold", "warm"):
            result = await env.client.call_tool(
                "fetch", {"database": DB, "table": table, "url": url}
            )
            row = result.structured_content["data"][0]
            assert not set(row) & set(WITHHELD)
            assert row["title"] and row["source_url"] == url and row["published_date"]
            assert row["_citation"].endswith(f"— {url}")
            _clean(result.content[0].text)


@pytest.mark.parametrize("table", FEEDS)
@pytest.mark.parametrize(
    "arguments",
    [
        {"columns": ["{c}"]},
        {"columns": ["title", "{c}"]},
        {"sort": "{c}"},
        {"sort": "-{c}"},
        {"filters": [{"column": "{c}", "op": "contains", "value": "x"}]},
        {"filters": [{"column": "{c}", "op": "exact", "value": "x"}]},
    ],
    ids=["columns", "columns-mixed", "sort", "sort-desc", "filter-contains", "filter-exact"],
)
@pytest.mark.parametrize("column", WITHHELD)
async def test_query_table_treats_withheld_text_like_a_nonexistent_column(
    table: str, arguments: dict, column: str
) -> None:
    """Selecting, sorting or filtering on `summary` / `content_text` is the
    same error as naming a column that does not exist, with the same upstream
    requests (none to the table) — cold and warm."""

    def fill(name: str) -> dict:
        return {
            k: (
                [
                    ({**x, "column": name} if isinstance(x, dict) else x.replace("{c}", name))
                    for x in v
                ]
                if isinstance(v, list)
                else v.replace("{c}", name)
            )
            for k, v in copy.deepcopy(arguments).items()
        }

    base = {"database": DB, "table": table}
    up_named, up_missing = _upstream(table), _upstream(table)
    async with catalog_env(up_named) as env:
        named = [
            await env.client.call_tool(
                "query_table", {**base, **fill(column)}, raise_on_error=False
            )
            for _ in ("cold", "warm")
        ]
    async with catalog_env(up_missing) as env:
        missing = [
            await env.client.call_tool(
                "query_table", {**base, **fill(MISSING)}, raise_on_error=False
            )
            for _ in ("cold", "warm")
        ]
    for got, expected in zip(named, missing, strict=True):
        text = _error_text(got)
        assert text.startswith("unknown_column:")
        assert text == _error_text(expected).replace(MISSING, column)
        _clean(got.content[0].text)
    assert _requests(up_named) == _requests(up_missing)
    assert (("other", DB, table)) not in _requests(up_named), "the table was never read"


@pytest.mark.parametrize("table", FEEDS)
async def test_default_query_table_and_describe_table_omit_newsroom_text(table: str) -> None:
    up = _upstream(table)
    async with catalog_env(up) as env:
        for _ in ("cold", "warm"):
            listed = await env.client.call_tool("query_table", {"database": DB, "table": table})
            described = await env.client.call_tool(
                "describe_table", {"database": DB, "table": table}
            )
            tables = await env.client.call_tool("list_tables", {"database": DB})
            for row in listed.structured_content["data"]:
                assert not set(row) & set(WITHHELD) and "retrieved_content" not in row
            schema = described.structured_content["data"][0]
            names = {c["name"] for c in schema["columns"]}
            assert not names & set(WITHHELD)
            assert not set(schema["available_columns"]) & set(WITHHELD)
            assert not set(schema["light_columns"]) & set(WITHHELD)
            assert {"title", "published_date", "source_url"} <= names
            assert "summary" not in schema["description"].lower()
            for entry in tables.structured_content["data"]:
                assert "summary" not in entry["description"].lower()
            for response in (listed, described, tables):
                _clean(response.content[0].text)


async def test_describe_table_looks_the_same_whether_the_text_exists_upstream() -> None:
    """Hidden vs nonexistent: a feed whose upstream table has no `summary` /
    `content_text` column describes exactly like one that has them."""
    table = "mlaw_news"
    present, absent = _upstream(table), _upstream(table)
    for column in WITHHELD:
        absent.drop_column(DB, table, column)
    async with catalog_env(present) as env:
        a = await env.client.call_tool("describe_table", {"database": DB, "table": table})
    async with catalog_env(absent) as env:
        b = await env.client.call_tool("describe_table", {"database": DB, "table": table})
    assert a.structured_content["data"] == b.structured_content["data"]
    assert _requests(present) == _requests(absent)


# ---------------------------------------------------------------------------
# search — rows, and what is sent upstream
# ---------------------------------------------------------------------------


def _search_requests(up, table: str) -> list:
    return [
        r
        for r, s in zip(up.requests, up.seen, strict=True)
        if s.kind == RECORD and s.table == table
    ]


class _Recording(FilteringUpstream):
    """Keeps the raw upstream requests next to `seen`."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.requests: list = []

    async def __call__(self, request):
        self.requests.append(request)
        return await super().__call__(request)


@pytest.mark.parametrize("ranking", RANKINGS)
@pytest.mark.parametrize("coverage", [True, False], ids=["coverage", "legacy-shape"])
async def test_newsroom_search_rows_carry_no_text(monkeypatch, ranking, coverage) -> None:
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    up = _Recording(rows=0)
    for table in FEEDS:
        up.set_rows(DB, table, RECORD, _rows(table))
    scope = {"collections": ["newsrooms"]} if coverage else {"databases": [DB]}
    async with catalog_env(up) as env:
        for _ in ("cold", "warm"):
            result = await env.client.call_tool("search", {"query": "retention", **scope})
            rows = result.structured_content["data"]
            assert {r["table"] for r in rows} == set(FEEDS)
            for r in rows:
                assert r["summary"] is None and r["match_context"] is None
                assert r["title"] and r["url"] and r["date"]
            _clean(result.content[0].text)
            assert result.structured_content["pagination"]["failed_tables"] == 0
    # Nothing sent upstream asks for the withheld columns either.
    for request in up.requests:
        assert "summary" not in request.url.params.get_list("_col")
        assert "content_text" not in request.url.params.get_list("_col")


async def test_legacy_search_sends_the_title_column_parameter_for_newsrooms_only(
    monkeypatch,
) -> None:
    """The request, not the mock's answer, is the proof: a newsroom feed is
    searched with `_search_title=` and NO bare `_search=` (which would match
    the summary); every other table still sends the bare `_search=`."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "legacy")
    up = _Recording(rows=1)
    async with catalog_env(up) as env:
        await env.client.call_tool("search", {"query": "retention", "databases": [DB, "pdpc"]})
    for table in FEEDS:
        (request,) = _search_requests(up, table)
        keys = [k for k, _ in request.url.params.multi_items()]
        assert keys.count("_search_title") == 1
        assert "_search" not in keys
        assert not [k for k in keys if k.startswith("_search") and k != "_search_title"]
        assert "retention" in request.url.params["_search_title"]
        assert "sql" not in keys and "_searchmode" not in keys
    for table in ("enforcement_decisions", "guidance_by_topic", "regulatory_guidance"):
        (request,) = _search_requests(up, table)
        keys = [k for k, _ in request.url.params.multi_items()]
        assert keys.count("_search") == 1
        assert not [k for k in keys if k.startswith("_search_")]


@pytest.mark.parametrize("ranking", ["bm25", "bm25_rrf"])
async def test_ranked_search_matches_the_title_column_for_newsrooms_only(
    monkeypatch, ranking
) -> None:
    """SQL paths: every MATCH on a newsroom index is column-qualified
    (`"<fts>"."title" MATCH :search_query`); the caller's query is still only
    the bound parameter. Other tables keep the table-level MATCH."""
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    up = _Recording(rows=1)
    async with catalog_env(up) as env:
        await env.client.call_tool("search", {"query": "retention", "databases": [DB, "pdpc"]})
    for table in FEEDS:
        (request,) = _search_requests(up, table)
        sql = request.url.params["sql"]
        fts = f'"{table}_fts"'
        assert sql.count(" MATCH ") >= 1
        assert sql.count(f'{fts}."title" MATCH :search_query') == sql.count(" MATCH ")
        assert f"{fts} MATCH" not in sql
        assert "retention" not in sql and "summary" not in sql.replace("AS _snippet", "")
        assert "retention" in request.url.params["search_query"]
        assert "_search" not in request.url.params and "_search_title" not in request.url.params
    (request,) = _search_requests(up, "guidance_by_topic")
    sql = request.url.params["sql"]
    assert '"guidance_by_topic_fts" MATCH :search_query' in sql
    assert '."title" MATCH' not in sql


async def test_fts_warmer_uses_the_same_restricted_match(monkeypatch) -> None:
    """The warmer reuses the production builders, so it never issues a
    whole-index match on a newsroom feed either."""
    from mcp_zeeker.core.fts_warmer import FtsWarmer

    for ranking in ("legacy", "bm25_rrf"):
        monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
        up = _Recording(rows=1)
        async with catalog_env(up):
            outcome = await FtsWarmer().warm_once()
        for table in FEEDS:
            assert outcome[f"{DB}.{table}"] == "ok"
            (request,) = _search_requests(up, table)
            params = request.url.params
            assert "_search" not in params
            sql = params.get("sql")
            if ranking == "legacy":
                assert sql is None and "_search_title" in params
            else:
                assert sql.count('."title" MATCH :search_query') == sql.count(" MATCH ") == 1
        (other,) = _search_requests(up, "guidance_by_topic")
        if ranking == "legacy":
            assert "_search" in other.url.params
        else:
            assert '"guidance_by_topic_fts" MATCH :search_query' in other.url.params["sql"]


# ---------------------------------------------------------------------------
# The channel still closes on anything unreviewed
# ---------------------------------------------------------------------------


def _public(up, table: str):
    from mcp_zeeker.core.config_lookup import public_table
    from mcp_zeeker.core.datasette_client import DatabaseSummary

    return public_table(DB, table, DatabaseSummary.model_validate(up.schema[DB]))


def _set_index(up, table: str, columns: list[str]) -> None:
    fts = f"{table}_fts"
    for t in up.schema[DB]["tables"]:
        if t["name"] == fts:
            t["columns"] = [*columns, fts, "rank"]


@pytest.mark.parametrize(
    ("index", "open_"),
    [
        (["title", "summary"], True),  # the reviewed index
        (["title"], True),  # upstream dropped the withheld field
        (["title", "summary", "content_text"], False),  # an UNDECLARED index field
        (["title", "summary", "undeclared_marker"], False),
        (["summary"], False),  # the approved field is not indexed
        (["title", "category"], False),  # a public field that was never reviewed for search
    ],
)
def test_record_channel_opens_only_for_the_reviewed_index(index: list[str], open_: bool) -> None:
    up = _upstream("mlaw_news")
    _set_index(up, "mlaw_news", index)
    public = _public(up, "mlaw_news")
    assert public is not None
    assert public.permits(Operation.SEARCH_RECORD) is open_
    assert not set(public.columns) & set(WITHHELD)
    # Structured query and fetch are unaffected by the index.
    assert public.permits(Operation.STRUCTURED_QUERY) and public.permits(Operation.URL_FETCH)


@pytest.mark.parametrize("how", ["no-sidecar", "no-index", "empty-index"])
def test_record_channel_stays_closed_when_the_index_is_unknown(how: str) -> None:
    """An index whose columns cannot be read is never assumed to be the
    reviewed one: the channel is closed (and nothing raises)."""
    up = _upstream("mlaw_news")
    if how == "no-sidecar":
        up.drop_sidecar(DB, "mlaw_news")
    elif how == "no-index":
        up.drop_index(DB, "mlaw_news")
    else:
        _set_index(up, "mlaw_news", [])
    public = _public(up, "mlaw_news")
    assert public is not None
    assert public.permits(Operation.SEARCH_RECORD) is False
    assert public.permits(Operation.STRUCTURED_QUERY) and public.permits(Operation.URL_FETCH)


@pytest.mark.parametrize("ranking", RANKINGS)
async def test_undeclared_index_field_is_a_skipped_target(monkeypatch, ranking) -> None:
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    up = _Recording(rows=1)
    _set_index(up, "mlaw_news", ["title", "summary", "content_text"])
    async with catalog_env(up) as env:
        result = await env.client.call_tool(
            "search", {"query": "retention", "collections": ["newsrooms"]}
        )
    gap = next(
        t
        for t in result.structured_content["pagination"]["coverage"]["targets"]
        if t["table"] == "mlaw_news"
    )
    assert (gap["status"], gap["reason"]) == ("skipped", "index_missing")
    assert not _search_requests(up, "mlaw_news")


async def test_title_column_withheld_closes_the_channel(monkeypatch) -> None:
    """If the approved match field itself stops being public there is nothing
    left to match on: the target is skipped, never matched on the summary."""
    monkeypatch.setattr(
        config, "HIDDEN_COLUMNS", {**config.HIDDEN_COLUMNS, f"{DB}.mlaw_news": {"title"}}
    )
    up = _upstream("mlaw_news")
    assert _public(up, "mlaw_news").permits(Operation.SEARCH_RECORD) is False


# ---------------------------------------------------------------------------
# Real FTS5: a column-qualified MATCH cannot be talked out of its column
# ---------------------------------------------------------------------------

HOSTILE = [
    SUMMARY_CANARY,
    f'"{SUMMARY_CANARY}"',
    f"{SUMMARY_CANARY}*",
    f"summary:{SUMMARY_CANARY}",
    f"summary : {SUMMARY_CANARY}",
    f"{{summary}} : {SUMMARY_CANARY}",
    f"{{title summary}} : {SUMMARY_CANARY}",
    f"- title : {SUMMARY_CANARY}",
    f"-title:{SUMMARY_CANARY}",
    f"zzz) OR summary : ({SUMMARY_CANARY}",
    f'zzz") OR summary : ("{SUMMARY_CANARY}',
    f"zzz OR summary : {SUMMARY_CANARY}",
    f"zzz OR (summary : {SUMMARY_CANARY})",
    f"(summary : {SUMMARY_CANARY}) OR zzz",
    f"NOT zzz AND {SUMMARY_CANARY}",
    f"{SUMMARY_CANARY} NOT zzz",
    f"NEAR({SUMMARY_CANARY} release)",
    f"^{SUMMARY_CANARY}",
    f"summary : ^{SUMMARY_CANARY}",
    f"title : zzz OR {SUMMARY_CANARY}",
    f"{SUMMARY_CANARY} AND summary : {SUMMARY_CANARY}",
    f'{SUMMARY_CANARY}" OR "summary" : "{SUMMARY_CANARY}',
    f"'{SUMMARY_CANARY}'",
    f"{SUMMARY_CANARY}) --",
    f"{SUMMARY_CANARY}'; SELECT summary FROM mlaw_news --",
]


def _newsroom_db() -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    try:
        con.execute("CREATE VIRTUAL TABLE _probe USING fts5(x)")
    except sqlite3.OperationalError:  # pragma: no cover - environment check
        pytest.fail("this SQLite has no FTS5: the column-filter proof cannot run")
    con.executescript(
        """
        CREATE TABLE mlaw_news(
            id INTEGER PRIMARY KEY, source_url TEXT, category TEXT, title TEXT,
            published_date TEXT, content_text TEXT, summary TEXT, created_at TEXT);
        CREATE VIRTUAL TABLE mlaw_news_fts USING fts5(
            title, summary, content='mlaw_news', content_rowid='id');
        """
    )
    rows = [
        (
            1,
            "https://x.test/1",
            "press",
            "Law reform release",
            "2026-01-01",
            "body",
            f"{SUMMARY_CANARY} only in the summary",
            "t",
        ),
        (
            2,
            "https://x.test/2",
            "press",
            f"{SUMMARY_CANARY} in the title",
            "2026-01-02",
            "body",
            "plain summary",
            "t",
        ),
        (
            3,
            "https://x.test/3",
            "speech",
            "Unrelated release",
            "2026-01-03",
            "body",
            f"release {SUMMARY_CANARY} {SUMMARY_CANARY}",
            "t",
        ),
    ]
    con.executemany("INSERT INTO mlaw_news VALUES (?,?,?,?,?,?,?,?)", rows)
    con.execute(
        "INSERT INTO mlaw_news_fts(rowid, title, summary) SELECT id, title, summary FROM mlaw_news"
    )
    return con


def _newsroom_sql(query: str) -> tuple[str, dict]:
    decl = config.CATALOG.table(DB, "mlaw_news")
    preview = resolve_preview_columns(DB, "mlaw_news", set(decl.fields))
    assert preview is not None
    return build_bm25_sql(
        DB, "mlaw_news", "mlaw_news_fts", ["title", "summary"], preview, query, 20
    )


def test_real_fts5_title_match_finds_titles_and_reports_only_their_count() -> None:
    con = _newsroom_db()
    sql, params = _newsroom_sql(escape_user_query(SUMMARY_CANARY))
    rows = con.execute(sql, params).fetchall()
    assert [r["source_url"] for r in rows] == ["https://x.test/2"]
    # The total is the title-only count: no summary match leaks through it.
    assert [r["_total"] for r in rows] == [1]
    assert "summary" not in rows[0].keys() and "content_text" not in rows[0].keys()
    # Sanity: the same word DOES match two more rows on the whole index.
    whole = con.execute(
        "SELECT count(*) FROM mlaw_news_fts WHERE mlaw_news_fts MATCH ?", (SUMMARY_CANARY,)
    ).fetchone()[0]
    assert whole == 3


@pytest.mark.parametrize("hostile", HOSTILE)
@pytest.mark.parametrize("escaped", [True, False], ids=["sanitised", "raw"])
def test_real_fts5_hostile_queries_never_match_the_summary(hostile: str, escaped: bool) -> None:
    """Whatever the query says — column prefixes naming `summary`, negated
    column sets, parentheses, quotes, NOT, NEAR — the rows returned are rows
    whose TITLE matches. Checked with the production sanitiser and, as
    defence in depth, with the raw text bound unsanitised."""
    con = _newsroom_db()
    sql, params = _newsroom_sql(escape_user_query(hostile) if escaped else hostile)
    assert hostile not in sql, "the query travels only as the bound parameter"
    try:
        rows = con.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return  # a syntax error matches nothing; upstream answers 400
    # Rows 1 and 3 carry the canary ONLY in their summary; nothing in any
    # title matches the other words used. Only the title row can come back.
    assert {r["source_url"] for r in rows} <= {"https://x.test/2"}
    assert all(r["_total"] == 1 for r in rows)


def test_real_fts5_hostile_queries_would_reach_the_summary_on_the_whole_index() -> None:
    """The control for the test above: the same queries, matched against the
    whole index (what the search did before), DO return summary-only rows —
    so the column-qualified MATCH is what keeps them out."""
    con = _newsroom_db()
    leaked = 0
    for hostile in HOSTILE:
        try:
            rows = con.execute(
                "SELECT rowid FROM mlaw_news_fts WHERE mlaw_news_fts MATCH ?", (hostile,)
            ).fetchall()
        except sqlite3.OperationalError:
            continue
        leaked += bool({r["rowid"] for r in rows} & {1, 3})
    assert leaked >= 8


def test_snippet_reentry_keeps_the_title_restriction_if_snippets_are_enabled(
    monkeypatch,
) -> None:
    """The newsroom feeds have no snippet today (`NULL AS _snippet`), so the
    snippet re-entry's MATCH is not exercised by the requests above. Should a
    feed ever get a snippet, its re-entry must match the title column too,
    never the whole index (the summary)."""
    monkeypatch.setattr(
        config,
        "SEARCH_SNIPPET_SUPPRESSED",
        config.SEARCH_SNIPPET_SUPPRESSED - {f"{DB}.mlaw_news"},
    )
    sql, _ = _newsroom_sql(escape_user_query("retention"))
    assert "NULL AS _snippet" not in sql
    assert sql.count(" MATCH ") >= 2
    assert sql.count('"mlaw_news_fts"."title" MATCH :search_query') == sql.count(" MATCH ")
    rows = _newsroom_db().execute(sql, {"search_query": escape_user_query(SUMMARY_CANARY)})
    assert [r["source_url"] for r in rows.fetchall()] == ["https://x.test/2"]
