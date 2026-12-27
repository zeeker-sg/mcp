"""EVID-1 — evidence a caller can cite and tell apart (acceptance rows 07, 08).

"Coverage-enabled rows add `collection`, `source_type`, `summary_origin` and
`lookup` (tool and approved arguments, or a publisher link). Give a URL-keyed
fetch route only when supported. Mark unknown origins explicitly. [...]
Distinguish metadata rights from body-text permissions."

Drives the real `search` tool (and the tools a `lookup` names) through the
in-memory MCP client against an upstream that plays the whole reviewed catalog,
in every ranking mode. Committed fixtures only; no network.
"""

from __future__ import annotations

import json
import re

import httpx
import pytest
from pydantic import BaseModel, ConfigDict

from mcp_zeeker import config
from mcp_zeeker.core import evidence
from mcp_zeeker.core.catalog import PRIMARY_SOURCE_TYPES, SourceType, SummaryOrigin
from mcp_zeeker.core.evidence import LABEL_KEYS
from tests.core.evidence_fusion_scenarios import (
    U_JUDGMENT,
    U_OTHER_JUDGMENT,
    WIRE_ROWS,
    snapshot_row,
)
from tests.perf.catalog_upstream import RECORD, SNAPSHOT, CatalogUpstream, catalog_env
from tests.perf.harness import freeze_retrieved_at

pytestmark = pytest.mark.strict_fts_index

RANKINGS = ["legacy", "bm25", "bm25_rrf"]
QUERY = "retention"
BASE = json.loads(
    (
        __import__("pathlib").Path(__file__).parents[1]
        / "fixtures"
        / "evidence"
        / "rrf_base_outputs.json"
    ).read_text()
)

SEARCHABLE = [c for c in config.CATALOG.collections if c.id != "citing-cases"]


@pytest.fixture(autouse=True)
def _frozen(monkeypatch) -> None:
    freeze_retrieved_at(monkeypatch)


@pytest.fixture(params=RANKINGS)
def ranking(request, monkeypatch) -> str:
    monkeypatch.setattr(config, "SEARCH_RANKING", request.param)
    return request.param


class FilteringUpstream(CatalogUpstream):
    """The catalog upstream, but table-rows requests (query_table, fetch and
    the fragment parent join) honour `<col>__exact` filters and `_col`
    projection over the rows set with `set_rows(..., RECORD, ...)` — so a
    `lookup` followed literally really selects rows by its arguments."""

    def _respond(self, seen, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if (
            seen.kind == "other"
            and seen.table not in (None, "_zeeker_schemas")
            and self._known(seen.database, seen.table)
            and (seen.database, seen.table, RECORD) in self._rows_override
        ):
            rows = [dict(r) for r in self._rows_override[(seen.database, seen.table, RECORD)]]
            for key, value in params.multi_items():
                if key.endswith("__exact"):
                    col = key[: -len("__exact")]
                    rows = [r for r in rows if r.get(col) is not None and str(r[col]) == value]
            total = len(rows)
            rows = rows[: int(params.get("_size", "50"))]
            wanted = params.get_list("_col")
            if wanted:
                pks = set(SNAPSHOT[seen.database]["tables"][seen.table].get("primary_keys") or [])
                rows = [{c: r.get(c) for c in r if c in wanted or c in pks} for r in rows]
            return httpx.Response(
                200,
                json={
                    "rows": rows,
                    "next": None,
                    "truncated": False,
                    "filtered_table_rows_count": total,
                },
            )
        return super()._respond(seen, request)


def _distinct_urls(db: str, table: str, row: dict, i: int) -> dict:
    """Give every URL-ish column a different value (the snapshot rows share
    one), so a preview or lookup that read the wrong URL column would show."""
    for c in list(row):
        if (c.endswith("url") or c in ("link", "source_link")) and isinstance(row[c], str):
            if row[c].startswith("https://example.test/"):
                row[c] = f"https://example.test/{db}/{table}/{c}/{i}"
    return row


def _rows_for(db: str, table: str, n: int = 2, **overrides) -> list[dict]:
    return [
        {**_distinct_urls(db, table, snapshot_row(db, table, i), i), **overrides} for i in range(n)
    ]


def _upstream_for(collections: list[str]) -> FilteringUpstream:
    up = FilteringUpstream(rows=0)
    for cid in collections:
        coll = config.CATALOG.collection(cid)
        for table in coll.tables:
            rows = _rows_for(coll.database, table)
            if table in ("guidance_by_topic", "regulatory_guidance"):
                # Two distinct guidance records on one page (row 06).
                shared = "https://example.test/pdpc/shared-page"
                rows = [
                    {
                        **_distinct_urls(
                            coll.database, table, snapshot_row(coll.database, table, i), i
                        ),
                        "page_url": shared,
                    }
                    for i in (0, 1)
                ]
            up.set_rows(coll.database, table, RECORD, rows)
    return up


async def _search(env, **kwargs):
    return await env.client.call_tool("search", {"query": QUERY, "limit": 50, **kwargs})


# ---------------------------------------------------------------------------
# Labels — every searchable collection, every ranking mode
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("collection", [c.id for c in SEARCHABLE])
async def test_coverage_rows_carry_declared_labels(ranking, collection) -> None:
    coll = config.CATALOG.collection(collection)
    async with catalog_env(_upstream_for([collection])) as env:
        result = await _search(env, collections=[collection])
    body = result.structured_content
    assert json.loads(result.content[0].text) == body  # text block mirrors it
    rows = body["data"]
    assert rows, "the scenario must serve rows"
    assert {r["table"] for r in rows} <= set(coll.tables)
    for row in rows:
        decl = config.CATALOG.table(row["database"], row["table"])
        assert row["collection"] == collection
        assert row["source_type"] == decl.source_type.value
        # Unknown origins are marked explicitly — never omitted, never guessed.
        assert row["summary_origin"] == decl.summary_origin.value
        assert row["text_policy"] == decl.text_policy
        assert list(row)[-len(LABEL_KEYS) :] == list(LABEL_KEYS)


async def test_unknown_summary_origin_is_explicit_and_ai_summaries_are_labelled(ranking) -> None:
    async with catalog_env(_upstream_for(["case-notes", "hansard"])) as env:
        result = await _search(env, collections=["case-notes", "hansard"])
    by_table = {r["table"]: r for r in result.structured_content["data"]}
    assert by_table["cookies"]["summary_origin"] == SummaryOrigin.UNKNOWN.value == "unknown"
    assert by_table["hansard_reports"]["summary_origin"] == "zeeker_ai"
    assert by_table["hansard_reports"]["text_policy"] == "process-only"


async def test_guidance_summary_is_shown_and_labelled_publisher(ranking) -> None:
    """Maintainer decisions of 27 December 2026: the guidance `summary` is the
    PDPC's own page text, held under government copyright (process-only), and
    it is shown the way an enforcement decision summary is — in the preview,
    with the short matched-text quote in the ranked modes."""
    async with catalog_env(_upstream_for(["enforcement", "guidance"])) as env:
        result = await _search(env, collections=["enforcement", "guidance"])
    rows = result.structured_content["data"]
    guidance = [r for r in rows if r["collection"] == "guidance"]
    enforcement = [r for r in rows if r["collection"] == "enforcement"]
    assert {r["table"] for r in guidance} == {"guidance_by_topic", "regulatory_guidance"}
    assert enforcement
    for row in guidance:
        assert row["summary_origin"] == SummaryOrigin.PUBLISHER.value == "publisher"
        assert row["text_policy"] == "process-only"
        assert row["summary"] and row["summary"].startswith(f"{row['table']} summary")
    # Same treatment as enforcement rows: a quote in the ranked modes only.
    quoted = {r["match_context"] is not None for r in enforcement}
    assert quoted == {ranking != "legacy"}
    assert {r["match_context"] is not None for r in guidance} == quoted
    # Still closed for guidance: no URL fetch route is offered.
    assert {r["lookup"]["tool"] for r in guidance} == {"query_table"}


async def test_enforcement_rows_keep_their_summary_under_the_copyright_note(ranking) -> None:
    """Recording the PDPC's text as government copyright changes a label, not
    what an enforcement search row carries."""
    async with catalog_env(_upstream_for(["enforcement"])) as env:
        result = await _search(env, collections=["enforcement"])
    rows = result.structured_content["data"]
    assert rows and {r["table"] for r in rows} == {"enforcement_decisions"}
    for row in rows:
        assert row["text_policy"] == "process-only"
        assert row["summary"]
        assert row["license"] == "CC-BY-4.0"  # the index licence, unchanged


async def test_derived_rows_are_labelled_apart_from_the_primary_record(ranking) -> None:
    """A case summary, an extracted issue and the judgment they discuss carry
    different source types; only the judgment's is a primary-record type. No
    `primary source` pointer is emitted: the catalog declares none (open
    data-steward gate) — the row's own URL is its only locator."""
    up = _upstream_for(["case-notes", "judgments"])
    for (db, table, channel), rows in WIRE_ROWS.items():
        if db in ("sg-law-cookies", "zeeker-judgements") and channel == RECORD:
            up.set_rows(db, table, channel, rows)
    async with catalog_env(up) as env:
        result = await _search(env, collections=["case-notes", "judgments"])
    at_url = [r for r in result.structured_content["data"] if r["url"] == U_JUDGMENT]
    kinds = {(r["table"], r["source_type"]) for r in at_url}
    assert ("cookies", "case_summary") in kinds
    assert ("judgment_issues", "case_summary") in kinds
    assert ("judgments", "court_decision") in kinds
    for r in at_url:
        primary = SourceType(r["source_type"]) in PRIMARY_SOURCE_TYPES
        assert primary == (r["table"] == "judgments" and r["database"] == "zeeker-judgements")
        assert "primary_source" not in r


# ---------------------------------------------------------------------------
# lookup — followed literally, it retrieves that row
# ---------------------------------------------------------------------------


def _same_record(found: dict, row: dict, locator: str) -> bool:
    return found.get(locator) == row["url"]


@pytest.mark.parametrize("collection", [c.id for c in SEARCHABLE])
async def test_lookup_followed_literally_retrieves_that_row(ranking, collection) -> None:
    async with catalog_env(_upstream_for([collection])) as env:
        result = await _search(env, collections=[collection])
        rows = result.structured_content["data"]
        assert rows
        for row in rows:
            lookup = row["lookup"]
            # A fetch route also names its exact query_table fallback for a
            # shared URL (review 2, R03); every other route is tool+arguments.
            expected = {"tool", "arguments"}
            if lookup.get("tool") == "fetch":
                expected.add("if_ambiguous")
            assert set(lookup) == expected, "a public tool route exists"
            decl = config.CATALOG.table(row["database"], row["table"])
            locator = config.CITATION_LOCATOR_COLUMNS[(row["database"], row["table"])]
            if lookup["tool"] == "fetch":
                # URL-keyed fetch only where the URL is a reviewed unique key.
                assert decl.unique_url and decl.url_column == locator
                assert lookup["arguments"] == {
                    "database": row["database"],
                    "table": row["table"],
                    "url": row["url"],
                }
            else:
                assert lookup["tool"] == "query_table"
                assert not decl.unique_url
                assert lookup["arguments"] == {
                    "database": row["database"],
                    "table": row["table"],
                    "filters": [{"column": locator, "op": "exact", "value": row["url"]}],
                }
            followed = await env.client.call_tool(lookup["tool"], lookup["arguments"])
            got = followed.structured_content["data"]
            assert got, (row["table"], "the lookup must find the record")
            # Every row returned is that source; the searched row is among them.
            assert all(_same_record(g, row, locator) for g in got)
            assert any(g.get("_citation") == row["_citation"] for g in got)
            if "if_ambiguous" in lookup:
                alt = lookup["if_ambiguous"]
                assert alt["tool"] == "query_table"
                assert alt["arguments"]["filters"][0] == {
                    "column": locator,
                    "op": "exact",
                    "value": row["url"],
                }
                # It may return several records; each is at this URL and the
                # searched row is among them (the caller compares title/date).
                narrowed = await env.client.call_tool(alt["tool"], alt["arguments"])
                narrowed_rows = narrowed.structured_content["data"]
                assert all(_same_record(g, row, locator) for g in narrowed_rows)
                assert any(g.get("_citation") == row["_citation"] for g in narrowed_rows)


async def test_guidance_lookup_returns_every_record_sharing_the_page_not_an_arbitrary_one(
    ranking,
) -> None:
    async with catalog_env(_upstream_for(["guidance"])) as env:
        result = await _search(env, collections=["guidance"])
        row = result.structured_content["data"][0]
        followed = await env.client.call_tool(row["lookup"]["tool"], row["lookup"]["arguments"])
    assert row["lookup"]["tool"] == "query_table"
    assert len(followed.structured_content["data"]) == 2


async def test_fetch_route_only_while_fetch_is_open(ranking) -> None:
    """Withdraw the judgment's URL column upstream: URL fetch closes, so the
    lookup degrades to the exact structured filter — or to the publisher link
    when no public tool can select the row."""
    from mcp_zeeker.core.catalog import Operation

    labels = evidence.table_labels("pdpc", "enforcement_decisions", None)
    assert labels.lookup("https://x") == {"publisher_url": "https://x"}

    class _Closed:
        column_set = frozenset({"decision_url"})

        def permits(self, op):
            return op is Operation.STRUCTURED_QUERY

    labels = evidence.table_labels("pdpc", "enforcement_decisions", _Closed())
    assert labels.lookup("https://x")["tool"] == "query_table"


# ---------------------------------------------------------------------------
# Example response, private names, upstream text
# ---------------------------------------------------------------------------


def _forbidden_names() -> set[str]:
    out: set[str] = set()
    for cols in config.HIDDEN_COLUMNS.values():
        out |= set(cols)
    for tables in config.HIDDEN_TABLES.values():
        out |= set(tables)
    for w in config.CATALOG.withheld:
        out.add(w.table)
    return {n for n in out if n and len(n) > 3}


async def test_labels_hold_no_private_name_hidden_column_or_upstream_text(ranking) -> None:
    ids = [c.id for c in SEARCHABLE]
    up = _upstream_for(ids)
    marker = "UPSTREAM_TEXT_MARKER_7f3e"
    for cid in ids:
        coll = config.CATALOG.collection(cid)
        for table in coll.tables:
            rows = up._rows_override[(coll.database, table, RECORD)]
            for r in rows:
                for k, v in list(r.items()):
                    if isinstance(v, str) and "example.test" not in v:
                        r[k] = f"{v} {marker}"
    async with catalog_env(up) as env:
        result = await _search(env, collections=ids[:9])
    forbidden = _forbidden_names()
    rows = result.structured_content["data"]
    assert rows
    for row in rows:
        labels = json.dumps({k: row[k] for k in LABEL_KEYS})
        assert marker not in labels
        for name in forbidden:
            assert not re.search(rf"\b{re.escape(name)}\b", labels), name
        for v in (row["collection"], row["source_type"], row["summary_origin"]):
            assert re.fullmatch(r"[a-z0-9_-]+", v)


async def test_example_response_guidance_and_enforcement(monkeypatch) -> None:
    """The full example quoted in docs/envelope.md (bm25_rrf)."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25_rrf")
    up = FilteringUpstream(rows=0)
    up.set_rows(
        "pdpc", "enforcement_decisions", RECORD, _rows_for("pdpc", "enforcement_decisions", 1)
    )
    up.set_rows("pdpc", "regulatory_guidance", RECORD, _rows_for("pdpc", "regulatory_guidance", 1))
    async with catalog_env(up) as env:
        result = await env.client.call_tool(
            "search", {"query": QUERY, "collections": ["guidance", "enforcement"], "limit": 2}
        )
    rows = result.structured_content["data"]
    assert [r["collection"] for r in rows] == ["enforcement", "guidance"]
    assert rows[0]["lookup"]["tool"] == "fetch"
    assert rows[1]["lookup"]["tool"] == "query_table"
    assert rows[1]["lookup"]["arguments"]["filters"][0]["column"] == "page_url"


# ---------------------------------------------------------------------------
# Legacy invariance — no new key, no null; strict row model; same dispatch
# ---------------------------------------------------------------------------

LEGACY_ROW_KEYS = (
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
)


class _LegacyRow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None
    date: str | None
    summary: str | None
    url: str | None
    database: str
    table: str
    score: float | None = None
    match_context: str | None
    license: str
    license_url: str | None
    citation: str
    fused_score: float | None = None


def _strict(row: dict) -> _LegacyRow:
    data = {k.lstrip("_"): v for k, v in row.items()}
    return _LegacyRow.model_validate(data)


@pytest.mark.parametrize(
    "scope",
    [{}, {"databases": ["pdpc"]}, {"databases": ["sg-law-cookies", "zeeker-judgements"]}],
)
async def test_legacy_rows_gain_no_key_in_any_mode(ranking, scope) -> None:
    up = _upstream_for([c.id for c in SEARCHABLE])
    async with catalog_env(up) as env:
        result = await _search(env, **scope)
    body = result.structured_content
    assert "coverage" not in body["pagination"]
    rows = body["data"]
    assert rows
    expected_keys = [*LEGACY_ROW_KEYS, *(["_fused_score"] if ranking == "bm25_rrf" else [])]
    for row in rows:
        assert list(row) == expected_keys
        _strict(row)
    text = result.content[0].text
    for key in LABEL_KEYS:
        assert f'"{key}"' not in text
    assert json.loads(text) == body


async def test_labels_cost_no_upstream_request(ranking, monkeypatch) -> None:
    """Dispatch count of a collection search is the same with labels as with
    the label step bypassed; and the legacy search never computes labels."""
    from mcp_zeeker.tools import search as search_module

    calls = []
    real = evidence.table_labels

    def counting(*args, **kwargs):
        calls.append(args[:2])
        return real(*args, **kwargs)

    monkeypatch.setattr(search_module, "table_labels", counting)
    async with catalog_env(_upstream_for(["guidance", "enforcement"])) as env:
        await _search(env, databases=["pdpc"])
        assert calls == [], "a legacy search computes no label"
        legacy_seen = sorted(env.upstream.dispatched())
        env.upstream.reset_records()
        await _search(env, collections=["guidance", "enforcement"])
        labelled_seen = sorted(env.upstream.dispatched())
        env.upstream.reset_records()
        original = search_module._emit_rows

        def unlabelled(hits, plan, *, coverage, surfaces=None):
            return original(hits, plan, coverage=False)

        monkeypatch.setattr(search_module, "_emit_rows", unlabelled)
        await _search(env, collections=["guidance", "enforcement"])
        bare_seen = sorted(env.upstream.dispatched())
    assert calls, "the collection search labelled its rows"
    assert len(set(calls)) == len(calls), "labels are computed once per table"
    assert labelled_seen == bare_seen
    assert legacy_seen == labelled_seen  # same targets: pdpc's three record/passage lists


# ---------------------------------------------------------------------------
# Fusion at the wire (bm25_rrf): separate sources, rollback switch
# ---------------------------------------------------------------------------


def _wire_upstream() -> CatalogUpstream:
    up = CatalogUpstream(rows=0)
    for (db, t, ch), rows in WIRE_ROWS.items():
        up.set_rows(db, t, ch, rows)
    return up


async def _wire_search():
    async with catalog_env(_wire_upstream()) as env:
        res = await env.client.call_tool("search", {"query": QUERY, "limit": 20})
    return {"structured_content": res.structured_content, "text": res.content[0].text}


async def test_rollback_switch_restores_base_fusion_byte_for_byte(monkeypatch) -> None:
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25_rrf")
    monkeypatch.setattr(config, "SEARCH_RRF_SEPARATE_SOURCES", False)
    got = await _wire_search()
    assert got == BASE["wire_default_scope_bm25_rrf"]
    assert got["text"] == BASE["wire_default_scope_bm25_rrf"]["text"]


async def test_distinct_evidence_sharing_a_url_stays_separate_at_the_wire(monkeypatch) -> None:
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25_rrf")
    assert config.SEARCH_RRF_SEPARATE_SOURCES is True  # the default
    got = (await _wire_search())["structured_content"]["data"]
    at = {(r["url"], r["database"], r["table"]) for r in got}
    # Base fused all three into the cookie row; now each source is its own row.
    assert (U_JUDGMENT, "sg-law-cookies", "cookies") in at
    assert (U_JUDGMENT, "sg-law-cookies", "judgment_issues") in at
    assert (U_JUDGMENT, "zeeker-judgements", "judgments") in at
    # The commentary and the judgment it links to: two rows, two citations.
    assert (U_OTHER_JUDGMENT, "sglawwatch", "commentaries") in at
    assert (U_OTHER_JUDGMENT, "zeeker-judgements", "judgments") in at
    # The judgment's passage hit fused into the judgment record (one row).
    judgments = [r for r in got if r["table"] == "judgments" and r["url"] == U_JUDGMENT]
    assert len(judgments) == 1
    assert judgments[0]["_fused_score"] == pytest.approx(1 / 62 + 1 / 61)
    # Deterministic: the same request twice gives the same bytes.
    again = (await _wire_search())["structured_content"]["data"]
    assert again == got
