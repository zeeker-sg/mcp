"""Acceptance-matrix row 01 (PUB-1): unreviewed upstream data never becomes public.

The fake upstream below is adversarial. On top of the captured Datasette
fixtures it exposes:

- an unreviewed TABLE (`zz_mrk_q7_table`) in zeeker-judgements, with its own
  FTS index, whose name, columns and values carry a marker;
- an unreviewed COLUMN (`zz_mrk_q7_col`) on approved tables
  (`judgments`, `judgments_fragments`, `headlines`), returned in EVERY row
  whatever `_col=` asked for (an upstream that ignores projections);
- an unreviewed column inside an approved table's FTS INDEX
  (`sglawwatch.headlines_fts` gains `zz_mrk_q7_idx`);
- `/-/metadata.json` descriptions for the unreviewed table and column
  (metadata is display text, never a visibility input).

No marker may appear in any tool response, error message or captured log
record for calls that do not themselves name the marker. A caller naming an
unreviewed identifier gets the byte-identical error a nonexistent identifier
gets (modulo the echoed identifier). Finally, hiding an approved field
upstream and refreshing metadata closes access to it.
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging

import httpx
import pytest
from fastmcp import Client

from mcp_zeeker import config
from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache
from mcp_zeeker.core.datasette_client import DatasetteClient
from mcp_zeeker.core.fragment_join import ParentPKCache
from mcp_zeeker.core.metadata_cache import MetadataCache
from mcp_zeeker.server import mcp
from tests.perf.harness import FIXTURES, FakeUpstream, _load, freeze_retrieved_at

# Acceptance evidence runs without the test-stub FTS sidecar synthesis.
pytestmark = pytest.mark.strict_fts_index

TABLE = "zz_mrk_q7_table"
COL = "zz_mrk_q7_col"
IDX = "zz_mrk_q7_idx"
VALUE = "ZZ-MRK-VALUE-Q7"
MARKERS = ("mrk_q7", "MRK-VALUE-Q7")

JUDGMENT_URL = "https://www.elitigation.sg/gd/s/2026_SGDC_136"
# The URL the captured parent-lookup fixture stores: the fragment join answers
# only the parent whose stored URL is the one requested (review 2, R01).
FRAGMENT_PARENT_URL = "https://www.elitigation.sg/gd/s/2026_SGFC_46"


def _with_markers(meta: dict, db: str) -> dict:
    meta = copy.deepcopy(meta)
    tables = meta["tables"]
    for t in tables:
        if db == "zeeker-judgements" and t["name"] in ("judgments", "judgments_fragments"):
            t["columns"].append(COL)
        if db == "sglawwatch" and t["name"] == "headlines":
            t["columns"].append(COL)
            t["columns"].append(IDX)
        if db == "sglawwatch" and t["name"] == "headlines_fts":
            t["columns"].insert(0, IDX)
    if db == "zeeker-judgements":
        tables.append(
            {
                "name": TABLE,
                "hidden": False,
                "count": 3,
                "columns": ["title", "source_url", COL],
                "primary_keys": [],
                "fts_table": f"{TABLE}_fts",
            }
        )
        tables.append(
            {
                "name": f"{TABLE}_fts",
                "hidden": True,
                "count": None,
                "columns": ["title", COL, f"{TABLE}_fts", "rank"],
                "primary_keys": [],
                "fts_table": f"{TABLE}_fts",
            }
        )
    return meta


class MarkerUpstream(FakeUpstream):
    """Fixture upstream plus unreviewed markers; ignores `_col` projections."""

    def __init__(self, *, hide_summary: bool = False, **kw) -> None:
        super().__init__(**kw)
        self.hide_summary = hide_summary

    def _route(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = request.url.params
        parts = [p for p in path.split("/") if p]
        if path == "/-/metadata.json":
            resp = super()._route(request)
            meta = copy.deepcopy(resp.json()) if resp.status_code == 200 else {}
            dbs = meta.setdefault("databases", {})
            for db, table in (
                ("zeeker-judgements", TABLE),
                ("zeeker-judgements", "judgments"),
                ("sglawwatch", "headlines"),
            ):
                tmeta = dbs.setdefault(db, {}).setdefault("tables", {}).setdefault(table, {})
                if table == TABLE:
                    tmeta["description"] = f"described {VALUE}"
                tmeta.setdefault("columns", {})[COL] = f"column {VALUE}"
            return httpx.Response(200, json=meta)
        if len(parts) == 1 and parts[0].endswith(".json") and "sql" not in params:
            db = parts[0][: -len(".json")]
            resp = super()._route(request)
            if resp.status_code != 200:
                return resp
            meta = _with_markers(resp.json(), db)
            if self.hide_summary and db == "zeeker-judgements":
                for t in meta["tables"]:
                    if t["name"] == "judgments":
                        t["columns"].remove("summary")
            return httpx.Response(200, json=meta)
        if len(parts) == 2 and parts[1].endswith(".json"):
            db, table = parts[0], parts[1][: -len(".json")]
            if table == TABLE:
                body = {
                    "rows": [{"title": VALUE, "source_url": VALUE, COL: VALUE}],
                    "columns": ["title", "source_url", COL],
                    "next": None,
                    "truncated": False,
                    "filtered_table_rows_count": 1,
                }
                return httpx.Response(200, json=body)
            if table == "judgments" and "_sort_desc" in params:
                return self._mark(
                    _load(FIXTURES / "fragments/zeeker_judgements__judgments__parent_lookup.json")
                )
            if table == "judgments_fragments":
                return self._mark(
                    _load(FIXTURES / "fragments/zeeker_judgements__judgments_fragments__page1.json")
                )
        resp = super()._route(request)
        if resp.status_code == 200 and len(parts) == 2:
            return self._mark(resp.json())
        return resp

    def _mark(self, body: dict) -> httpx.Response:
        body = copy.deepcopy(body)
        for row in body.get("rows") or []:
            row[COL] = VALUE
            row[IDX] = VALUE
            if self.hide_summary and "summary" in row:
                row["summary"] = VALUE
        if "columns" in body:
            body["columns"] = [*body["columns"], COL, IDX]
        return httpx.Response(200, json=body)


@contextlib.asynccontextmanager
async def marker_env(upstream: FakeUpstream):
    async with httpx.AsyncClient(
        base_url=config.UPSTREAM_URL, transport=httpx.MockTransport(upstream)
    ) as http:
        mc_token = MetadataCache.bind(MetadataCache(http, config.UPSTREAM_URL, ttl=1800))
        dc = DatasetteClient(http)
        dc_token = DatasetteClient.bind(dc)
        dsc = DatabaseSummaryCache(dc, ttl=300)
        dsc_token = DatabaseSummaryCache.bind(dsc)
        pk_token = ParentPKCache.bind(ParentPKCache())
        try:
            async with Client(mcp) as client:
                yield client, dsc
        finally:
            ParentPKCache.reset(pk_token)
            DatabaseSummaryCache.reset(dsc_token)
            DatasetteClient.reset(dc_token)
            MetadataCache.reset(mc_token)
            for cls in (MetadataCache, DatasetteClient, DatabaseSummaryCache, ParentPKCache):
                cls.clear_singleton()


def _text(result) -> str:
    parts = [json.dumps(result.structured_content, ensure_ascii=False, default=str)]
    parts += [getattr(b, "text", "") for b in result.content]
    return "\n".join(parts)


def _leaks(text: str) -> list[str]:
    return [m for m in MARKERS if m in text]


# Calls that never name a marker: their responses must be marker-free.
CLEAN_CALLS: list[tuple[str, dict]] = [
    ("list_databases", {}),
    ("list_tables", {"database": "zeeker-judgements"}),
    ("list_tables", {"database": "sglawwatch"}),
    ("describe_table", {"database": "zeeker-judgements", "table": "judgments"}),
    ("describe_table", {"database": "zeeker-judgements", "table": "judgments_fragments"}),
    ("describe_table", {"database": "sglawwatch", "table": "headlines"}),
    ("query_table", {"database": "zeeker-judgements", "table": "judgments"}),
    (
        "query_table",
        {
            "database": "zeeker-judgements",
            "table": "judgments",
            "filters": [{"column": "court", "op": "exact", "value": "SGDC"}],
            "sort": "-decision_date",
            "columns": ["citation", "content_text"],
        },
    ),
    ("query_table", {"database": "sglawwatch", "table": "headlines"}),
    (
        "query_table",
        {
            "database": "zeeker-judgements",
            "table": "judgments_fragments",
            "filters": [{"column": "source_url", "op": "exact", "value": FRAGMENT_PARENT_URL}],
        },
    ),
    (
        "fetch",
        {"database": "zeeker-judgements", "table": "judgments", "url": JUDGMENT_URL},
    ),
    ("search", {"query": "appeal"}),
    ("search", {"query": "appeal", "databases": ["zeeker-judgements", "sglawwatch"]}),
]


@pytest.mark.parametrize("tool,args", CLEAN_CALLS, ids=lambda v: str(v)[:60])
async def test_no_marker_in_any_response_or_log(tool, args, monkeypatch, caplog, capsys):
    freeze_retrieved_at(monkeypatch)
    upstream = MarkerUpstream()
    with caplog.at_level(logging.DEBUG):
        async with marker_env(upstream) as (client, _):
            result = await client.call_tool(tool, args, raise_on_error=False)
    out = capsys.readouterr()
    log_text = "\n".join(r.getMessage() for r in caplog.records)
    assert not result.is_error, _text(result)[:400]
    assert not _leaks(_text(result)), _text(result)[:2000]
    assert not _leaks(log_text), log_text[-2000:]
    assert not _leaks(out.out + out.err)


async def test_unreviewed_table_is_not_counted_listed_or_searched(monkeypatch):
    freeze_retrieved_at(monkeypatch)
    upstream = MarkerUpstream()
    async with marker_env(upstream) as (client, _):
        dbs = await client.call_tool("list_databases", {})
        await client.call_tool("search", {"query": "appeal", "databases": ["zeeker-judgements"]})
    counts = {r["name"]: r["table_count"] for r in dbs.structured_content["data"]}
    # Fixture zeeker-judgements has judgments + judgments_fragments; the
    # unreviewed table must not be counted.
    assert counts["zeeker-judgements"] == 2
    assert not any(TABLE in p for p in upstream.paths), upstream.paths


async def test_unconfined_index_blocks_the_channel_but_not_its_neighbours(monkeypatch):
    freeze_retrieved_at(monkeypatch)
    upstream = MarkerUpstream()
    async with marker_env(upstream) as (client, _):
        res = await client.call_tool("search", {"query": "appeal", "databases": ["sglawwatch"]})
    searched = {p for p in upstream.paths if p.startswith("/sglawwatch/")}
    # headlines' index holds an unapproved column → never dispatched;
    # commentaries and about_singapore_law still are.
    assert "/sglawwatch/headlines.json" not in searched
    assert {"/sglawwatch/commentaries.json", "/sglawwatch/about_singapore_law.json"} <= searched
    tables = {r["table"] for r in res.structured_content["data"]}
    assert "headlines" not in tables
    assert "sglawwatch.headlines" not in res.structured_content["pagination"]["upstream_total_hits"]


def _strip_request_id(text: str) -> str:
    return text.split(" [request_id:")[0]


# (tool, args naming the unreviewed identifier, same args naming a nonexistent one)
NAMED_CALLS = [
    (
        "describe_table",
        {"database": "zeeker-judgements", "table": TABLE},
        {"database": "zeeker-judgements", "table": "zz_nope_tbl_q7"},
    ),
    (
        "query_table",
        {"database": "zeeker-judgements", "table": TABLE},
        {"database": "zeeker-judgements", "table": "zz_nope_tbl_q7"},
    ),
    (
        "fetch",
        {"database": "zeeker-judgements", "table": TABLE, "url": "https://x"},
        {"database": "zeeker-judgements", "table": "zz_nope_tbl_q7", "url": "https://x"},
    ),
    (
        "query_table",
        {"database": "zeeker-judgements", "table": "judgments", "columns": [COL]},
        {"database": "zeeker-judgements", "table": "judgments", "columns": ["zz_nope_col_q7"]},
    ),
    (
        "query_table",
        {"database": "zeeker-judgements", "table": "judgments", "sort": f"-{COL}"},
        {"database": "zeeker-judgements", "table": "judgments", "sort": "-zz_nope_col_q7"},
    ),
    (
        "query_table",
        {
            "database": "zeeker-judgements",
            "table": "judgments",
            "filters": [{"column": COL, "op": "exact", "value": "x"}],
        },
        {
            "database": "zeeker-judgements",
            "table": "judgments",
            "filters": [{"column": "zz_nope_col_q7", "op": "exact", "value": "x"}],
        },
    ),
    (
        "query_table",
        {"database": "sglawwatch", "table": "headlines", "columns": [IDX]},
        {"database": "sglawwatch", "table": "headlines", "columns": ["zz_nope_idx_q7"]},
    ),
]


@pytest.mark.parametrize("tool,named,missing", NAMED_CALLS, ids=lambda v: str(v)[:50])
async def test_unreviewed_and_nonexistent_identifiers_fail_identically(
    tool, named, missing, monkeypatch, caplog
):
    freeze_retrieved_at(monkeypatch)
    async with marker_env(MarkerUpstream()) as (client, _):
        a = await client.call_tool(tool, named, raise_on_error=False)
        b = await client.call_tool(tool, missing, raise_on_error=False)
    assert a.is_error and b.is_error
    name_a = json.dumps(named)
    # Substitute the nonexistent identifier with the unreviewed one: the
    # error texts must then be byte-identical.
    subs = {"zz_nope_tbl_q7": TABLE, "zz_nope_col_q7": COL, "zz_nope_idx_q7": IDX}
    text_b = _strip_request_id(b.content[0].text)
    for old, new in subs.items():
        text_b = text_b.replace(old, new)
    assert _strip_request_id(a.content[0].text) == text_b, (name_a, a.content[0].text)
    # And no marker VALUE leaks (the caller only sent names).
    assert "MRK-VALUE-Q7" not in a.content[0].text


async def test_hiding_an_approved_field_upstream_closes_access_after_refresh(monkeypatch):
    freeze_retrieved_at(monkeypatch)
    upstream = MarkerUpstream()
    async with marker_env(upstream) as (client, dsc):
        before = await client.call_tool(
            "query_table",
            {"database": "zeeker-judgements", "table": "judgments", "columns": ["summary"]},
            raise_on_error=False,
        )
        assert not before.is_error
        # Upstream hides `summary` (and would now serve a marker in it).
        upstream.hide_summary = True
        await dsc.force_refresh("zeeker-judgements")
        after_cols = await client.call_tool(
            "query_table",
            {"database": "zeeker-judgements", "table": "judgments", "columns": ["summary"]},
            raise_on_error=False,
        )
        after_default = await client.call_tool(
            "query_table", {"database": "zeeker-judgements", "table": "judgments"}
        )
        after_describe = await client.call_tool(
            "describe_table", {"database": "zeeker-judgements", "table": "judgments"}
        )
        # The only planned search target may now be closed (its index is no
        # longer confined to public fields); search then fails explicitly
        # instead of returning an empty list (SRCH-2). Either way: no marker.
        after_search = await client.call_tool(
            "search",
            {"query": "appeal", "databases": ["zeeker-judgements"]},
            raise_on_error=False,
        )
    assert after_cols.is_error
    assert after_cols.content[0].text.startswith(
        "unknown_column: Column not found: zeeker-judgements.judgments.summary"
    )
    for res in (after_default, after_describe, after_search):
        assert "MRK-VALUE-Q7" not in _text(res)
    if after_search.is_error:
        assert after_search.content[0].text.startswith(
            "upstream_unavailable: all search targets failed"
        )
    rows = after_default.structured_content["data"]
    assert rows and all("summary" not in r for r in rows)
    schema = after_describe.structured_content["data"][0]
    assert "summary" not in schema["available_columns"]
    assert "summary" not in schema["light_columns"]
