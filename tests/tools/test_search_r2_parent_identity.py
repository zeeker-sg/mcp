"""SRCH-1 / EVID-1 (second review, R02): "Match passages to records using the
actual parent identity."

INVARIANT. Two search hits are the same evidence only if they are the same
parent record — the same table and the same declared parent key — never
merely because they share a URL.

The first review folded a passage hit into "its" record by URL. In
`sglawwatch.about_singapore_law` (which does not declare unique URLs) two
chapters can share one `item_url`: chapter A matched as a record, chapter B
through a passage, and only A came back, `complete`, `limited=false`.

The parent key (`PassageSearch.key`, a private join column) now travels with
each hit on the record path and on the passage path, privately; hits fold
(plain `bm25`) or fuse (`bm25_rrf`) only when their keys are equal, and the
key is dropped before the response is built. No usable key at run time means
no merge: the hits stay separate.

`bm25_rrf` credited chapter A with chapter B's passage match as well (one
row, twice the fused score). With `SEARCH_RRF_SEPARATE_SOURCES` on (the
default) it now uses the same identity; the rollback switch still restores
the 3171d2f URL-only fusion exactly.
"""

from __future__ import annotations

import json
import re

import httpx
import pytest

from mcp_zeeker import config
from tests.perf.catalog_upstream import PASSAGE, RECORD, CatalogUpstream, catalog_env
from tests.perf.harness import freeze_retrieved_at

pytestmark = pytest.mark.strict_fts_index

# Ranking modes in which a passage and its record are matched by parent key.
KEYED = ["bm25", "bm25_rrf"]
RRF_K = 60
DB, TABLE, KEY = "sglawwatch", "about_singapore_law", "id"
SHARED_URL = "https://www.singaporelawwatch.sg/About-Singapore-Law/Overview"
OTHER_URL = "https://www.singaporelawwatch.sg/About-Singapore-Law/Commercial"
KEY_A, KEY_B = 987650001, 987650002
MISSING = object()  # the row has no parent-key column at all

_NAMED = re.compile(r'\."([^"]+)"')
_EXTRA = ("_score", "_total", "_snippet")


@pytest.fixture(autouse=True)
def _frozen(monkeypatch) -> None:
    freeze_retrieved_at(monkeypatch)


@pytest.fixture(params=KEYED)
def keyed(request, monkeypatch) -> str:
    monkeypatch.setattr(config, "SEARCH_RANKING", request.param)
    return request.param


class _Projecting(CatalogUpstream):
    """The catalog upstream, behaving like a real SQL endpoint: a ranked
    answer carries ONLY the columns its select list names (so a parent key
    the server did not ask for is not there to be read), and every snippet
    says which channel produced it. Records the SQL / `_col` of every search
    request."""

    def __init__(self) -> None:
        super().__init__(rows=0)
        self.requests: list[tuple[tuple, str | None, list[str]]] = []

    def _respond(self, seen, request):
        response = super()._respond(seen, request)
        if seen.kind not in (RECORD, PASSAGE):
            return response
        sql = request.url.params.get("sql")
        self.requests.append((seen.target, sql, request.url.params.get_list("_col")))
        if sql is None or response.status_code != 200:
            return response
        named = set(_NAMED.findall(sql.split("._score AS _score", 1)[0]))
        body = response.json()
        for i, row in enumerate(body["rows"]):
            row["_snippet"] = f"{seen.kind} snippet {i}"
        body["rows"] = [
            {k: v for k, v in row.items() if k in named or k in _EXTRA} for row in body["rows"]
        ]
        return httpx.Response(200, json=body)

    def sql_for(self, table: str, channel: str) -> str:
        return next(sql for target, sql, _ in self.requests if target == (DB, table, channel))


def _chapter(
    upstream: CatalogUpstream, key: object, title: str, url: str = SHARED_URL, table: str = TABLE
) -> dict:
    row: dict = {c: f"{table} {c}" for c in upstream._columns(DB, table)}
    row.update(title=title, item_url=url)
    if key is MISSING:
        row.pop(KEY, None)
    else:
        row[KEY] = key
    return row


def _upstream(record: list[dict], passage: list[dict]) -> _Projecting:
    upstream = _Projecting()
    upstream.set_rows(DB, TABLE, RECORD, record)
    upstream.set_rows(DB, TABLE, PASSAGE, passage)
    return upstream


async def _search(env, **arguments):
    return await env.client.call_tool(
        "search", {"query": "contract", "collections": ["commentary"], **arguments}
    )


def _chapters(result) -> list[dict]:
    return [r for r in result.structured_content["data"] if r["table"] == TABLE]


def _targets(result) -> dict[tuple[str, str], dict]:
    coverage = result.structured_content["pagination"]["coverage"]
    return {(t["table"], t["channel"]): t for t in coverage["targets"]}


def _coverage(result) -> dict:
    return result.structured_content["pagination"]["coverage"]


# ---------------------------------------------------------------------------
# The two required cases
# ---------------------------------------------------------------------------


async def test_distinct_chapters_sharing_a_url_are_both_returned(keyed) -> None:
    """Invariant: a shared URL does not make two records one. Chapter A
    matches as a record and chapter B through a passage; both are returned,
    each with its OWN match (A is not credited with B's passage)."""
    a, b = "Ch. 01 The Legal System", "Ch. 02 Contract Law"
    up = _Projecting()
    up.set_rows(DB, TABLE, RECORD, [_chapter(up, KEY_A, a)])
    up.set_rows(DB, TABLE, PASSAGE, [_chapter(up, KEY_B, b)])
    async with catalog_env(up) as env:
        result = await _search(env, limit=20)
        clipped = await _search(env, limit=1)

    rows = {r["title"]: r for r in _chapters(result)}
    assert set(rows) == {a, b}
    assert rows[a]["url"] == rows[b]["url"] == SHARED_URL
    assert rows[a]["match_context"] == "record snippet 0"
    assert rows[b]["match_context"] == "passage snippet 0"
    if keyed == "bm25_rrf":
        # One list each: A's score does not include B's passage match.
        assert rows[a]["_fused_score"] == rows[b]["_fused_score"] == 1 / (RRF_K + 1)
    # Coverage: two targets, one hit each, everything returned.
    assert _targets(result)[(TABLE, "record")]["hits"] == 1
    assert _targets(result)[(TABLE, "passage")]["hits"] == 1
    assert _coverage(result)["query_status"] == "complete"
    assert _coverage(result)["limited"] is False
    totals = result.structured_content["pagination"]["upstream_total_hits"]
    assert totals[f"{DB}.{TABLE}"] == 1 and totals[f"{DB}.{TABLE}_fragments"] == 1
    # Two pieces of evidence and room for one: the response says so.
    assert len(clipped.structured_content["data"]) == 1
    assert _coverage(clipped)["limited"] is True


async def test_record_and_passage_of_the_same_chapter_are_one_row(keyed) -> None:
    """Invariant: the same parent record is one piece of evidence. The
    record and a passage of the SAME chapter merge once (the record's copy
    is served on a rank tie), and nothing is reported as cut off."""
    title = "Ch. 02 Contract Law"
    up = _Projecting()
    up.set_rows(DB, TABLE, RECORD, [_chapter(up, KEY_A, title)])
    up.set_rows(DB, TABLE, PASSAGE, [_chapter(up, KEY_A, title)])
    async with catalog_env(up) as env:
        result = await _search(env, limit=20)
    rows = _chapters(result)
    assert [r["title"] for r in rows] == [title]
    assert rows[0]["match_context"] == "record snippet 0"
    if keyed == "bm25_rrf":
        # The genuine duplicate is credited with both of its own matches.
        assert rows[0]["_fused_score"] == 2 / (RRF_K + 1)
    assert _coverage(result)["limited"] is False
    assert _targets(result)[(TABLE, "record")]["hits"] == 1
    assert _targets(result)[(TABLE, "passage")]["hits"] == 1


# ---------------------------------------------------------------------------
# Siblings
# ---------------------------------------------------------------------------


async def test_same_chapter_merges_even_when_the_two_copies_show_different_urls(keyed) -> None:
    """Identity is the parent key, in both directions: one key is one record
    whatever URL each copy carries."""
    up = _Projecting()
    up.set_rows(DB, TABLE, RECORD, [_chapter(up, KEY_A, "Record copy", SHARED_URL)])
    up.set_rows(DB, TABLE, PASSAGE, [_chapter(up, KEY_A, "Passage copy", OTHER_URL)])
    async with catalog_env(up) as env:
        result = await _search(env, limit=20)
    assert [r["title"] for r in _chapters(result)] == ["Record copy"]


async def test_mixed_list_folds_only_the_matching_key(keyed) -> None:
    """Three chapters on one URL: A and C match as records, A and B through
    passages. A merges once; B and C are their own rows."""
    up = _Projecting()
    up.set_rows(
        DB,
        TABLE,
        RECORD,
        [_chapter(up, KEY_A, "Chapter A"), _chapter(up, 987650003, "Chapter C")],
    )
    up.set_rows(
        DB,
        TABLE,
        PASSAGE,
        [_chapter(up, KEY_B, "Chapter B"), _chapter(up, KEY_A, "Chapter A")],
    )
    async with catalog_env(up) as env:
        result = await _search(env, limit=20)
    assert sorted(r["title"] for r in _chapters(result)) == ["Chapter A", "Chapter B", "Chapter C"]
    assert _coverage(result)["limited"] is False


@pytest.mark.parametrize("passage_channel", ["open", "closed"])
async def test_two_record_hits_sharing_a_url_are_two_rows(keyed, passage_channel) -> None:
    """Invariant, within ONE list: two chapters that both match as records
    and share a URL are two rows — also when the passage channel happens to
    be closed (its index missing upstream). `bm25_rrf` needs the parent key
    for that and reads it either way; plain `bm25` never merges two rows of
    one list, so with the passage channel closed it has no use for the key
    and does not name it."""
    up = _Projecting()
    if passage_channel == "closed":
        up.drop_index(DB, f"{TABLE}_fragments")
    up.set_rows(
        DB, TABLE, RECORD, [_chapter(up, KEY_A, "Chapter A"), _chapter(up, KEY_B, "Chapter B")]
    )
    async with catalog_env(up) as env:
        result = await _search(env, limit=20)
    assert sorted(r["title"] for r in _chapters(result)) == ["Chapter A", "Chapter B"]
    assert _targets(result)[(TABLE, "record")]["hits"] == 2
    assert _coverage(result)["limited"] is False
    key_read = keyed == "bm25_rrf" or passage_channel == "open"
    assert (f'"{TABLE}"."{KEY}"' in up.sql_for(TABLE, RECORD)) is key_read


async def test_rollback_switch_restores_url_only_fusion(monkeypatch) -> None:
    """`SEARCH_RRF_SEPARATE_SOURCES=off` is the documented rollback to the
    3171d2f fusion: identity is the URL alone again, exactly as before."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25_rrf")
    monkeypatch.setattr(config, "SEARCH_RRF_SEPARATE_SOURCES", False)
    up = _Projecting()
    up.set_rows(DB, TABLE, RECORD, [_chapter(up, KEY_A, "Chapter A")])
    up.set_rows(DB, TABLE, PASSAGE, [_chapter(up, KEY_B, "Chapter B")])
    async with catalog_env(up) as env:
        result = await _search(env, limit=20)
    rows = _chapters(result)
    assert [r["title"] for r in rows] == ["Chapter A"]
    assert rows[0]["_fused_score"] == 2 / (RRF_K + 1)
    # ... request included: URL-only fusion reads no key, so none is named.
    assert f'"{TABLE}"."{KEY}"' not in up.sql_for(TABLE, RECORD)


@pytest.mark.parametrize(
    ("record_key", "passage_key", "merged"),
    [
        ("ch-02", "ch-02", True),  # a text key is a key
        ("ch-01", "ch-02", False),
        (987650001, "987650001", False),  # different values: not the same key
    ],
    ids=["equal_text", "different_text", "int_vs_text"],
)
async def test_text_keys_are_compared_exactly(keyed, record_key, passage_key, merged) -> None:
    up = _Projecting()
    up.set_rows(DB, TABLE, RECORD, [_chapter(up, record_key, "Record copy")])
    up.set_rows(DB, TABLE, PASSAGE, [_chapter(up, passage_key, "Passage copy")])
    async with catalog_env(up) as env:
        result = await _search(env, limit=20)
    assert len(_chapters(result)) == (1 if merged else 2)


@pytest.mark.parametrize(
    ("record_key", "passage_key"),
    [
        (MISSING, MISSING),
        (None, None),
        (KEY_A, MISSING),
        (MISSING, KEY_A),
        (KEY_A, None),
        (True, True),
        (1.5, 1.5),
        ("", ""),
        ([1], [1]),
        ({"id": 1}, {"id": 1}),
    ],
    ids=[
        "both_missing",
        "both_null",
        "passage_missing",
        "record_missing",
        "passage_null",
        "bool",
        "float",
        "empty_text",
        "list",
        "object",
    ],
)
async def test_no_usable_key_keeps_the_hits_separate(keyed, record_key, passage_key) -> None:
    """Invariant: without a usable parent key there is no identity to merge
    on — and the URL is never used instead. Same URL, same title, no usable
    key: two rows, both served, nothing claimed to be merged."""
    up = _Projecting()
    up.set_rows(DB, TABLE, RECORD, [_chapter(up, record_key, "Chapter")])
    up.set_rows(DB, TABLE, PASSAGE, [_chapter(up, passage_key, "Chapter")])
    async with catalog_env(up) as env:
        result = await _search(env, limit=20)
    rows = _chapters(result)
    assert [r["url"] for r in rows] == [SHARED_URL, SHARED_URL]
    assert sorted(r["match_context"] for r in rows) == ["passage snippet 0", "record snippet 0"]
    assert _coverage(result)["limited"] is False
    assert _coverage(result)["query_status"] == "complete"


async def test_key_column_absent_upstream_still_searches_records(keyed) -> None:
    """The key column missing upstream closes the passage channel (it cannot
    be joined) and the record search still runs — without naming the key."""
    up = _Projecting()
    up.drop_column(DB, TABLE, KEY)
    up.set_rows(DB, TABLE, RECORD, [_chapter(up, MISSING, "Chapter A")])
    async with catalog_env(up) as env:
        result = await _search(env, limit=20)
    assert [r["title"] for r in _chapters(result)] == ["Chapter A"]
    assert _targets(result)[(TABLE, "record")]["status"] == "completed"
    assert _targets(result)[(TABLE, "passage")]["status"] == "skipped"
    assert (DB, TABLE, PASSAGE) not in [t for t, _, _ in up.requests]
    assert f'"{KEY}"' not in up.sql_for(TABLE, RECORD)


# ---------------------------------------------------------------------------
# The key is private, and requested only where it is needed
# ---------------------------------------------------------------------------


async def test_parent_key_never_reaches_the_response(keyed) -> None:
    up = _Projecting()
    up.set_rows(DB, TABLE, RECORD, [_chapter(up, KEY_A, "Chapter A")])
    up.set_rows(DB, TABLE, PASSAGE, [_chapter(up, KEY_B, "Chapter B")])
    async with catalog_env(up) as env:
        covered = await _search(env, limit=20)
        legacy_shape = await env.client.call_tool(
            "search", {"query": "contract", "databases": [DB], "limit": 20}
        )
    for response in (covered, legacy_shape):
        wire = json.dumps(response.structured_content) + "".join(
            block.text for block in response.content
        )
        assert str(KEY_A) not in wire and str(KEY_B) not in wire
        for row in response.structured_content["data"]:
            assert KEY not in row and "_parent_key" not in row
    # A response without coverage keeps the 3171d2f row keys exactly.
    assert set(legacy_shape.structured_content["data"][0]) == {
        "title",
        "date",
        "summary",
        "url",
        "database",
        "table",
        "_score",
        "match_context",
        "license",
        "license_url",
        "_citation",
        *(["_fused_score"] if keyed == "bm25_rrf" else []),
    }


async def test_key_is_selected_only_for_a_table_that_declares_one(keyed) -> None:
    """The one column search names upstream that is not a public column: the
    declared parent key, on both paths of a table that declares a passage
    route — and on no other table."""
    up = _Projecting()
    up.set_rows(DB, TABLE, RECORD, [_chapter(up, KEY_A, "Chapter A")])
    up.set_rows(DB, TABLE, PASSAGE, [_chapter(up, KEY_A, "Chapter A")])
    async with catalog_env(up) as env:
        await _search(env, limit=20)
    assert f'"{TABLE}"."{KEY}"' in up.sql_for(TABLE, RECORD)
    assert f'p."{KEY}"' in up.sql_for(TABLE, PASSAGE)
    # `commentaries` declares no passage route: its key is never named.
    assert f'"{KEY}"' not in up.sql_for("commentaries", RECORD)
    assert KEY not in config.CATALOG.table(DB, TABLE).fields  # private: not a public field


@pytest.mark.parametrize("table", [TABLE, "commentaries"])
async def test_record_query_names_public_columns_and_at_most_the_key(keyed, table) -> None:
    """PUB-1 and SRCH-1 in one statement: the columns a record query names
    are exactly the table's search columns — resolved public columns only
    (second review, R10) — plus, for a table with a passage route, its
    declared parent key and nothing else."""
    from mcp_zeeker.core.datasette_client import DatabaseSummary
    from mcp_zeeker.core.search import _search_select_columns, declared_search_targets
    from tests.perf.catalog_upstream import snapshot_payload

    up = _Projecting()
    up.set_rows(DB, table, RECORD, [_chapter(up, KEY_A, "Chapter A", table=table)])
    async with catalog_env(up) as env:
        await _search(env, limit=20)
    sql = up.sql_for(table, RECORD)
    named = _NAMED.findall(sql.split("._score AS _score", 1)[0])
    targets = declared_search_targets(DB, DatabaseSummary.model_validate(snapshot_payload(DB)))
    record = next(r for r in targets.records if r.table == table)
    public = _search_select_columns(DB, table, record.preview)
    assert set(public) <= set(config.CATALOG.table(DB, table).fields)
    assert named == [*public, KEY] if table == TABLE else named == public


async def test_legacy_requests_never_name_the_key(monkeypatch) -> None:
    """No passage channel in legacy mode, so nothing to match: the table-API
    request is unchanged and never asks for the key."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "legacy")
    up = _Projecting()
    up.set_rows(DB, TABLE, RECORD, [_chapter(up, KEY_A, "Chapter A")])
    async with catalog_env(up) as env:
        result = await _search(env, limit=20)
    assert [r["title"] for r in _chapters(result)] == ["Chapter A"]
    (cols,) = [cols for target, _, cols in up.requests if target == (DB, TABLE, RECORD)]
    assert cols == ["title", "section", "item_url"]
    assert all(sql is None for _, sql, _ in up.requests)
