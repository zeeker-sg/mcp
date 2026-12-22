"""Acceptance-matrix row 01 (PUB-1), continued: ranked search modes and the
operation gates that close when upstream hides a field.

`tests/test_catalog_publication.py` runs its search calls in the offline
default ranking (`legacy`). Production with the owner token runs `bm25_rrf`,
which builds its own SQL (select list, bm25 weights, `snippet()` and the MaxP
passage join). These tests repeat the marker attack in `bm25` and `bm25_rrf`
and cover three gates no other test pinned:

- a passage channel whose fragment FTS index holds an unapproved column is
  blocked (the record channel of the same parent stays open);
- `fetch` closes when the declared URL column disappears upstream;
- the fragment parent join closes when the parent's URL column disappears
  upstream, and the join key then fails exactly like a nonexistent column,
  with the same upstream requests.
"""

from __future__ import annotations

import copy
import logging

import httpx
import pytest

from mcp_zeeker import config
from tests.perf.harness import freeze_retrieved_at
from tests.test_catalog_publication import COL, IDX, MarkerUpstream, _leaks, _text, marker_env

pytestmark = pytest.mark.strict_fts_index

JUDGMENT_URL = "https://www.elitigation.sg/gd/s/2026_SGDC_136"


class RankedMarkerUpstream(MarkerUpstream):
    """MarkerUpstream plus a SQL endpoint answering with marker-laden rows.

    `frag_index_marker` adds the unapproved column to judgments_fragments_fts;
    `hide_judgment_url` drops judgments.source_url from the summary.
    """

    def __init__(
        self, *, frag_index_marker: bool = False, hide_judgment_url: bool = False, **kw
    ) -> None:
        super().__init__(**kw)
        self.frag_index_marker = frag_index_marker
        self.hide_judgment_url = hide_judgment_url
        self.sqls: list[str] = []

    def _route(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        parts = [p for p in request.url.path.split("/") if p]
        if "sql" in params:
            self.sqls.append(params["sql"])
            row = {
                "title": "T",
                "case_name": "C",
                "summary": "S",
                "section": "s",
                "author": "A",
                "pub_date": "2026",
                "date": "2026",
                "citation": "[2026] SGDC 136",
                "court": "SGDC",
                "decision_date": "2026-01-01",
                "source_url": JUDGMENT_URL,
                "link": "https://example.org/c",
                "item_url": "https://example.org/a",
                "source_link": "https://example.org/h",
                "_score": -1.0,
                "_total": 1,
                "_snippet": "snip",
                COL: "ZZ-MRK-VALUE-Q7",
                IDX: "ZZ-MRK-VALUE-Q7",
            }
            return httpx.Response(200, json={"rows": [row], "columns": list(row)})
        resp = super()._route(request)
        if parts == ["zeeker-judgements.json"] and resp.status_code == 200:
            meta = copy.deepcopy(resp.json())
            for t in meta["tables"]:
                if self.frag_index_marker and t["name"] == "judgments_fragments_fts":
                    t["columns"].insert(0, COL)
                if self.hide_judgment_url and t["name"] == "judgments":
                    t["columns"].remove("source_url")
            return httpx.Response(200, json=meta)
        return resp


@pytest.mark.parametrize("ranking", ["bm25", "bm25_rrf"])
@pytest.mark.parametrize("databases", [None, ["zeeker-judgements", "sglawwatch"]])
async def test_ranked_search_sql_and_results_carry_no_marker(
    ranking, databases, monkeypatch, caplog, capsys
):
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    freeze_retrieved_at(monkeypatch)
    upstream = RankedMarkerUpstream()
    args: dict = {"query": "appeal"}
    if databases is not None:
        args["databases"] = databases
    with caplog.at_level(logging.DEBUG):
        async with marker_env(upstream) as (client, _):
            result = await client.call_tool("search", args, raise_on_error=False)
    out = capsys.readouterr()
    assert not result.is_error, _text(result)[:400]
    # The ranked path really ran: record and passage SQL were built.
    assert any('"judgments_fts"' in s for s in upstream.sqls)
    assert any('"judgments_fragments_fts"' in s for s in upstream.sqls)
    for sql in upstream.sqls:
        assert not _leaks(sql), sql
        # headlines' index holds an unapproved column: never queried.
        assert "headlines_fts" not in sql
    assert not _leaks(_text(result))
    assert not _leaks("\n".join(r.getMessage() for r in caplog.records))
    assert not _leaks(out.out + out.err)


@pytest.mark.parametrize("ranking", ["bm25", "bm25_rrf"])
async def test_unconfined_fragment_index_blocks_the_passage_channel_only(ranking, monkeypatch):
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    freeze_retrieved_at(monkeypatch)
    upstream = RankedMarkerUpstream(frag_index_marker=True)
    async with marker_env(upstream) as (client, _):
        result = await client.call_tool(
            "search", {"query": "appeal", "databases": ["zeeker-judgements"]}
        )
    # The passage SQL (MaxP over judgments_fragments_fts, whose snippet() could
    # quote the unapproved column) is never built; the record channel is.
    assert not any("judgments_fragments_fts" in s for s in upstream.sqls), upstream.sqls
    assert any('"judgments_fts"' in s for s in upstream.sqls)
    assert not _leaks(_text(result))


async def test_fetch_closes_when_the_url_column_disappears_upstream(monkeypatch):
    freeze_retrieved_at(monkeypatch)
    upstream = RankedMarkerUpstream(hide_judgment_url=True)
    async with marker_env(upstream) as (client, _):
        fetched = await client.call_tool(
            "fetch",
            {"database": "zeeker-judgements", "table": "judgments", "url": JUDGMENT_URL},
            raise_on_error=False,
        )
        described = await client.call_tool(
            "describe_table", {"database": "zeeker-judgements", "table": "judgments"}
        )
    assert fetched.is_error
    assert fetched.content[0].text.startswith(
        "unsupported_table_for_fetch: Table zeeker-judgements.judgments has no URL column"
    )
    # Closed before any row request.
    assert "/zeeker-judgements/judgments.json" not in upstream.paths
    schema = described.structured_content["data"][0]
    assert schema["url_keyed"] is False
    assert schema["supports_fragments"] is False


async def test_parent_join_closes_when_the_parent_url_disappears_upstream(monkeypatch):
    freeze_retrieved_at(monkeypatch)
    named = {
        "database": "zeeker-judgements",
        "table": "judgments_fragments",
        "filters": [{"column": "source_url", "op": "exact", "value": JUDGMENT_URL}],
    }
    missing = {**named, "filters": [{**named["filters"][0], "column": "zz_nope_col_q7"}]}
    up_a = RankedMarkerUpstream(hide_judgment_url=True)
    up_b = RankedMarkerUpstream(hide_judgment_url=True)
    async with marker_env(up_a) as (client, _):
        a = await client.call_tool("query_table", named, raise_on_error=False)
    async with marker_env(up_b) as (client, _):
        b = await client.call_tool("query_table", missing, raise_on_error=False)
    assert a.is_error and b.is_error
    text_a = a.content[0].text.split(" [request_id:")[0]
    text_b = b.content[0].text.split(" [request_id:")[0].replace("zz_nope_col_q7", "source_url")
    assert text_a == text_b
    assert text_a.startswith("unknown_column:")
    assert up_a.paths == up_b.paths
    assert not any(p.startswith("/zeeker-judgements/judgments") for p in up_a.paths)


@pytest.mark.parametrize("ranking", ["legacy", "bm25", "bm25_rrf"])
async def test_search_citation_never_reads_a_withheld_field(ranking, monkeypatch):
    """A declared field withheld by configuration (HIDDEN_COLUMNS) is closed
    on every path, including the `_citation` a search row carries — the same
    rule query_table and fetch apply (PUB-1: citations follow visibility)."""
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    monkeypatch.setattr(
        config,
        "HIDDEN_COLUMNS",
        {**config.HIDDEN_COLUMNS, "zeeker-judgements.judgments": {"court"}},
    )
    freeze_retrieved_at(monkeypatch)
    upstream = RankedMarkerUpstream()
    async with marker_env(upstream) as (client, _):
        searched = await client.call_tool(
            "search", {"query": "appeal", "databases": ["zeeker-judgements"]}
        )
        queried = await client.call_tool(
            "query_table", {"database": "zeeker-judgements", "table": "judgments", "limit": 1}
        )
    citations = [r["_citation"] for r in searched.structured_content["data"]]
    assert citations
    # Fixture / SQL rows carry court SGCA / SGDC; the withheld value never
    # reaches a citation (the template's court slot renders empty, exactly as
    # query_table renders it).
    assert all("(SGCA," not in c and "(SGDC," not in c for c in citations), citations
    assert "(, " in queried.structured_content["data"][0]["_citation"]
