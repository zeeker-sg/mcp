"""
PDPC guidance — discoverable and citable (PRD EVID-1; acceptance matrix row 06).

Reproduces the known-item failure from the research note: a scoped
`search(query='"Deemed Consent Checklist"', databases=["pdpc"])` returned zero
rows and zero failures, and `query_table` on either guidance table returned a
`_citation` holding only the retrieval timestamp. Both guidance tables use
`page_url`, which is not a default preview/citation URL candidate.

Fixtures under tests/fixtures/datasette/ were captured read-only from
data.zeeker.sg on 2026-12-22 (summaries trimmed):
  database_metadata/pdpc__guidance.json        — /pdpc.json table metadata
  pdpc__guidance_by_topic__light.json          — 3 rows (one with a PDF)
  pdpc__guidance_by_topic__no_pdf.json         — a row with blank pdf_url
  pdpc__regulatory_guidance__light.json        — 3 rows, all with a PDF
  pdpc__regulatory_guidance__no_pdf.json       — a row with blank pdf_url
  search/pdpc__guidance_by_topic__checklist.json — legacy FTS hit
The ranked (SQL) paths need the owner token upstream, so their responses are
synthesized from the same captured rows.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import httpx
import pytest
import pytest_httpx
from fastmcp.exceptions import ToolError

from mcp_zeeker import config
from mcp_zeeker.core.datasette_client import DatasetteClient
from mcp_zeeker.core.metadata_cache import MetadataCache

_FIXTURES = Path(__file__).parent.parent / "fixtures" / "datasette"
_GUIDANCE_TABLES = ("guidance_by_topic", "regulatory_guidance")
_CHECKLIST_TITLE = "Deemed Consent Checklist"
_CHECKLIST_URL = (
    "https://www.pdpc.gov.sg/-/media/files/pdpc/pdf-files/advisory-guidelines/"
    "ag-on-key-concepts/annex-b--assessment-checklist-for-deemed-consent-by-"
    "notification-1-feb-2021.pdf"
)
_ENFORCEMENT_ROW = {
    "title": "Voluntary Undertaking by Stepup (Sup) Pte Ltd",
    "organisation": "Stepup (Sup) Pte Ltd",
    "decision_type": "Voluntary Undertakings",
    "decision_date": "2026-04-09",
    "decision_url": "https://www.pdpc.gov.sg/organisations/regulations-decisions/"
    "enforcement-decisions/voluntary-undertaking-by-stepup-sup-pte-ltd",
    "summary": "",
}


def _load(rel: str) -> dict:
    return json.loads((_FIXTURES / rel).read_text())


def _pdpc_summary(*, drop_fts_for: set[str] | None = None) -> dict:
    """Captured /pdpc.json metadata; optionally remove a table's FTS index."""
    payload = copy.deepcopy(_load("database_metadata/pdpc__guidance.json"))
    for t in payload["tables"]:
        if t["name"] in (drop_fts_for or set()):
            t["fts_table"] = None
    if drop_fts_for:
        payload["tables"] = [
            t
            for t in payload["tables"]
            if not any(t["name"] == f"{name}_fts" for name in drop_fts_for)
        ]
    return payload


def _db_url(name: str) -> str:
    return f"{config.UPSTREAM_URL.rstrip('/')}/{name}.json"


def _table_url_re(database: str, table: str) -> re.Pattern[str]:
    base = re.escape(config.UPSTREAM_URL.rstrip("/"))
    return re.compile(rf"^{base}/{re.escape(database)}/{re.escape(table)}\.json(\?.*)?$")


def _sql_url_re(database: str) -> re.Pattern[str]:
    base = re.escape(config.UPSTREAM_URL.rstrip("/"))
    return re.compile(rf"^{base}/{re.escape(database)}\.json\?.*$")


def _rows_payload(rows: list[dict], *, total: int | None = None) -> dict:
    return {
        "rows": rows,
        "columns": list(rows[0].keys()) if rows else [],
        "next": None,
        "truncated": False,
        "filtered_table_rows_count": len(rows) if total is None else total,
    }


def _empty_schema_payload() -> dict:
    return {"columns": ["resource_name", "column_definitions"], "rows": []}


def _table_requests(httpx_mock: pytest_httpx.HTTPXMock, database: str, table: str) -> list:
    suffix = f"/{database}/{table}.json"
    return [r for r in httpx_mock.get_requests() if r.url.path.endswith(suffix)]


def _sql_texts(httpx_mock: pytest_httpx.HTTPXMock) -> list[str]:
    return [r.url.params["sql"] for r in httpx_mock.get_requests() if "sql" in r.url.params]


def _checklist_row() -> dict:
    row = dict(_load("search/pdpc__guidance_by_topic__checklist.json")["rows"][0])
    row.pop("rowid", None)
    return row


@pytest.fixture
async def datasette_client(httpx_mock: pytest_httpx.HTTPXMock):
    async with httpx.AsyncClient(base_url=config.UPSTREAM_URL) as http:
        dc = DatasetteClient(http)
        token = DatasetteClient.bind(dc)
        yield dc
        DatasetteClient.reset(token)


@pytest.fixture
async def metadata_cache(httpx_mock: pytest_httpx.HTTPXMock):
    httpx_mock.add_response(
        url=f"{config.UPSTREAM_URL}/-/metadata.json",
        json={"databases": {}},
        is_reusable=True,
        is_optional=True,
    )
    async with httpx.AsyncClient(base_url=config.UPSTREAM_URL) as http:
        mc = MetadataCache(http, config.UPSTREAM_URL, ttl=0)
        token = MetadataCache.bind(mc)
        yield mc
        MetadataCache.reset(token)
        MetadataCache.clear_singleton()


def _stub_query_table(httpx_mock: pytest_httpx.HTTPXMock, table: str, rows: list[dict]) -> None:
    httpx_mock.add_response(url=_db_url("pdpc"), json=_pdpc_summary(), is_reusable=True)
    httpx_mock.add_response(
        url=f"{config.UPSTREAM_URL.rstrip('/')}/pdpc/_zeeker_schemas.json",
        json=_empty_schema_payload(),
        is_optional=True,
    )
    httpx_mock.add_response(url=_table_url_re("pdpc", table), json=_rows_payload(rows))


def _upstream_projection(row: dict, cols: list[str]) -> dict:
    """What Datasette returns for a `_col=` projection (rowid always included)."""
    return {"rowid": 1, **{c: row.get(c) for c in cols}}


# ---------------------------------------------------------------------------
# query_table — narrow projection keeps a usable citation (EVID-1 bullet 2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("table", "fixture"),
    [
        ("guidance_by_topic", "pdpc__guidance_by_topic__light.json"),
        ("guidance_by_topic", "pdpc__guidance_by_topic__no_pdf.json"),
        ("regulatory_guidance", "pdpc__regulatory_guidance__light.json"),
        ("regulatory_guidance", "pdpc__regulatory_guidance__no_pdf.json"),
    ],
)
async def test_title_only_projection_has_usable_citation(
    datasette_client,
    metadata_cache,
    frozen_retrieved_at,
    httpx_mock: pytest_httpx.HTTPXMock,
    table: str,
    fixture: str,
) -> None:
    """`columns=["title"]` returns only `title` plus `_citation`, and the
    citation carries the title, the publisher (PDPC), the date and the
    page_url locator — with or without a PDF. Citation inputs are fetched
    internally and stripped from the row."""
    from mcp_zeeker.tools.retrieval import query_table

    source = _load(fixture)["rows"][0]
    httpx_mock.add_response(url=_db_url("pdpc"), json=_pdpc_summary(), is_reusable=True)
    httpx_mock.add_response(
        url=f"{config.UPSTREAM_URL.rstrip('/')}/pdpc/_zeeker_schemas.json",
        json=_empty_schema_payload(),
        is_optional=True,
    )

    def _project(request: httpx.Request) -> httpx.Response:
        cols = request.url.params.get_list("_col")
        return httpx.Response(200, json=_rows_payload([_upstream_projection(source, cols)]))

    httpx_mock.add_callback(_project, url=_table_url_re("pdpc", table))

    envelope = await query_table("pdpc", table, columns=["title"])

    assert len(envelope.data) == 1
    row = envelope.data[0]
    assert set(row) == {"title", "_citation"}, f"extra projected fields: {set(row)}"
    citation = row["_citation"]
    assert source["title"].strip() in citation
    assert "PDPC" in citation
    assert source["page_url"] in citation
    assert source["published_date"] in citation
    assert citation != f" (retrieved {frozen_retrieved_at.isoformat()})"
    # The PDF link is never needed to cite the row.
    req = _table_requests(httpx_mock, "pdpc", table)[0]
    assert "page_url" in req.url.params.get_list("_col")
    if not source["pdf_url"]:
        assert "pdf_url" not in citation


@pytest.mark.parametrize("table", _GUIDANCE_TABLES)
async def test_default_projection_is_the_explicit_light_set(
    datasette_client, metadata_cache, httpx_mock: pytest_httpx.HTTPXMock, table: str
) -> None:
    """Without `columns`, the declared light set is requested — not every
    visible column (no operational `imported_on`). The set includes `summary`
    since the maintainer's decision of 27 December 2026 to show it."""
    from mcp_zeeker.tools.retrieval import query_table

    rows = [
        {k: v for k, v in r.items() if k != "rowid"}
        for r in _load(f"pdpc__{table}__light.json")["rows"]
    ]
    _stub_query_table(httpx_mock, table, rows)

    envelope = await query_table("pdpc", table)

    cols = _table_requests(httpx_mock, "pdpc", table)[0].url.params.get_list("_col")
    assert cols == config.LIGHT_COLUMNS[f"pdpc.{table}"]
    assert "summary" in cols and "imported_on" not in cols
    for row in envelope.data:
        assert set(row) == {*config.LIGHT_COLUMNS[f"pdpc.{table}"], "_citation"}
        assert row["page_url"] in row["_citation"]


async def test_exact_title_lookup_finds_checklist(
    datasette_client, metadata_cache, httpx_mock: pytest_httpx.HTTPXMock
) -> None:
    """The exact structured lookup EVID-1 asks for while URL fetch stays off:
    a title `exact` filter."""
    from mcp_zeeker.tools.retrieval import query_table

    _stub_query_table(httpx_mock, "guidance_by_topic", [_checklist_row()])

    envelope = await query_table(
        "pdpc",
        "guidance_by_topic",
        filters=[{"column": "title", "op": "exact", "value": _CHECKLIST_TITLE}],
        columns=["title"],
    )

    req = _table_requests(httpx_mock, "pdpc", "guidance_by_topic")[0]
    assert req.url.params.get_list("title__exact") == [_CHECKLIST_TITLE]
    assert envelope.data[0]["title"] == _CHECKLIST_TITLE
    assert _CHECKLIST_URL in envelope.data[0]["_citation"]


@pytest.mark.parametrize("table", _GUIDANCE_TABLES)
@pytest.mark.parametrize("blank", ["", None, "   "])
async def test_query_table_fails_explicitly_on_missing_page_url(
    datasette_client,
    metadata_cache,
    httpx_mock: pytest_httpx.HTTPXMock,
    caplog: pytest.LogCaptureFixture,
    table: str,
    blank: str | None,
) -> None:
    """A guidance row without a page_url cannot be cited. The call fails with
    the fixed upstream_unavailable literal — never a timestamp-only citation,
    never a silently dropped row."""
    from mcp_zeeker.tools.retrieval import query_table

    good = {**_checklist_row(), "page_url": "https://www.pdpc.gov.sg/a"}
    bad = {**_checklist_row(), "title": "UNCITABLE_CANARY", "page_url": blank}
    _stub_query_table(httpx_mock, table, [good, bad])

    with pytest.raises(ToolError) as exc_info:
        await query_table("pdpc", table, columns=["title"])

    assert str(exc_info.value) == "upstream_unavailable: upstream call failed"
    assert "UNCITABLE_CANARY" not in caplog.text


# Review comment 6: a non-blank value that is not an absolute http(s) URL with
# a host is not a source locator either.
_UNUSABLE_LOCATORS = [
    pytest.param("unavailable", id="placeholder"),
    pytest.param("/organisations/resources/guidance-by-topic/x", id="relative"),
    pytest.param("www.pdpc.gov.sg/x", id="no-scheme"),
    pytest.param(12345, id="non-string"),
    pytest.param("http://", id="no-host"),
    pytest.param("https://www.pdpc .gov.sg/x", id="space-in-host"),
    pytest.param("ftp://www.pdpc.gov.sg/x", id="other-scheme"),
]
_USABLE_LOCATORS = [
    pytest.param("https://www.pdpc.gov.sg/a", id="plain"),
    pytest.param("https://www.pdpc.gov.sg/files/annex b (1 feb).pdf", id="space-in-path"),
    pytest.param("HTTPS://Www.Pdpc.gov.sg/x", id="upper-case-scheme"),
]


@pytest.mark.parametrize("table", _GUIDANCE_TABLES)
@pytest.mark.parametrize("unusable", _UNUSABLE_LOCATORS)
async def test_query_table_fails_explicitly_on_unusable_page_url(
    datasette_client,
    metadata_cache,
    httpx_mock: pytest_httpx.HTTPXMock,
    caplog: pytest.LogCaptureFixture,
    table: str,
    unusable: object,
) -> None:
    """A placeholder, relative link or non-string in page_url is not a source
    locator: the call fails exactly like a blank one — same fixed literal, no
    row content in the log."""
    from mcp_zeeker.tools.retrieval import query_table

    good = {**_checklist_row(), "page_url": "https://www.pdpc.gov.sg/a"}
    bad = {**_checklist_row(), "title": "UNCITABLE_CANARY", "page_url": unusable}
    _stub_query_table(httpx_mock, table, [good, bad])

    with pytest.raises(ToolError) as exc_info:
        await query_table("pdpc", table, columns=["title"])

    assert str(exc_info.value) == "upstream_unavailable: upstream call failed"
    assert "UNCITABLE_CANARY" not in caplog.text
    assert str(unusable) not in caplog.text


@pytest.mark.parametrize("table", _GUIDANCE_TABLES)
@pytest.mark.parametrize("usable", _USABLE_LOCATORS)
async def test_query_table_emits_usable_page_url_as_stored(
    datasette_client,
    metadata_cache,
    httpx_mock: pytest_httpx.HTTPXMock,
    table: str,
    usable: str,
) -> None:
    """A real publisher link stays citable even with a space in its path or an
    upper-case scheme, and is emitted exactly as stored (no normalising)."""
    from mcp_zeeker.tools.retrieval import query_table

    _stub_query_table(httpx_mock, table, [{**_checklist_row(), "page_url": usable}])

    envelope = await query_table("pdpc", table, columns=["title", "page_url"])

    assert envelope.data[0]["page_url"] == usable
    assert envelope.data[0]["_citation"].endswith(f"— {usable}")


@pytest.mark.parametrize("table", _GUIDANCE_TABLES)
async def test_duplicate_page_url_rows_are_both_returned(
    datasette_client, metadata_cache, httpx_mock: pytest_httpx.HTTPXMock, table: str
) -> None:
    """Uniqueness of page_url is observed per table only; query_table must
    return every row and never collapse two documents sharing a URL."""
    from mcp_zeeker.tools.retrieval import query_table

    shared = "https://www.pdpc.gov.sg/shared"
    rows = [
        {**_checklist_row(), "title": "First document", "page_url": shared},
        {**_checklist_row(), "title": "Second document", "page_url": shared},
    ]
    _stub_query_table(httpx_mock, table, rows)

    envelope = await query_table("pdpc", table, columns=["title"])

    assert [r["title"] for r in envelope.data] == ["First document", "Second document"]
    assert all(shared in r["_citation"] for r in envelope.data)


# ---------------------------------------------------------------------------
# fetch stays disabled; describe_table advertises the exact lookup
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("table", _GUIDANCE_TABLES)
async def test_fetch_on_guidance_stays_unsupported(
    datasette_client, httpx_mock: pytest_httpx.HTTPXMock, table: str
) -> None:
    """URL fetch stays disabled until a reviewed key is stable and
    unambiguous: no table-row request, fixed unsupported_table_for_fetch."""
    from mcp_zeeker.tools.retrieval import fetch

    httpx_mock.add_response(url=_db_url("pdpc"), json=_pdpc_summary(), is_reusable=True)

    with pytest.raises(ToolError) as exc_info:
        await fetch("pdpc", table, _CHECKLIST_URL)

    assert str(exc_info.value).startswith("unsupported_table_for_fetch:")
    assert _table_requests(httpx_mock, "pdpc", table) == []


@pytest.mark.parametrize("table", _GUIDANCE_TABLES)
async def test_describe_table_guidance(
    datasette_client, metadata_cache, httpx_mock: pytest_httpx.HTTPXMock, table: str
) -> None:
    """describe_table exposes the light set, a description that points at
    the exact title lookup, column descriptions, url_keyed=False and no
    fragment support (passage routes are not reviewed)."""
    from mcp_zeeker.tools.discovery import describe_table

    httpx_mock.add_response(url=_db_url("pdpc"), json=_pdpc_summary(), is_reusable=True)
    httpx_mock.add_response(
        url=f"{config.UPSTREAM_URL.rstrip('/')}/pdpc/_zeeker_schemas.json",
        json=_empty_schema_payload(),
    )

    envelope = await describe_table("pdpc", table)

    schema = envelope.data[0]
    assert schema["light_columns"] == config.LIGHT_COLUMNS[f"pdpc.{table}"]
    assert schema["url_keyed"] is False
    assert schema["supports_fragments"] is False
    assert "exact" in schema["description"] and "title" in schema["description"]
    described = {c["name"]: c["description"] for c in schema["columns"]}
    for col in ("title", "published_date", "page_url", "pdf_url"):
        assert described[col], f"missing column description for {col}"


@pytest.mark.parametrize("table", _GUIDANCE_TABLES)
async def test_guidance_fragments_have_no_transparent_parent_join(
    datasette_client, metadata_cache, httpx_mock: pytest_httpx.HTTPXMock, table: str
) -> None:
    """The query_table parent join (FRAGMENT_PARENTS) stays off for guidance
    fragments. PUB-1 goes further: the direct query_table route on the guidance
    fragment tables is WITHDRAWN (its rows could only carry a timestamp-only
    `_citation`), so the table is unknown — byte-identical to a missing one —
    and no row request is made."""
    from mcp_zeeker.tools.retrieval import query_table

    assert f"pdpc.{table}_fragments" not in config.FRAGMENT_PARENTS
    httpx_mock.add_response(url=_db_url("pdpc"), json=_pdpc_summary(), is_reusable=True)

    with pytest.raises(ToolError) as exc_info:
        await query_table(
            "pdpc",
            f"{table}_fragments",
            filters=[{"column": "page_url", "op": "exact", "value": _CHECKLIST_URL}],
        )
    with pytest.raises(ToolError) as exc_missing:
        await query_table("pdpc", "zz_missing_fragments")

    assert str(exc_info.value) == "unknown_table: Table not found"
    assert str(exc_info.value) == str(exc_missing.value)
    assert _table_requests(httpx_mock, "pdpc", table) == []
    assert _table_requests(httpx_mock, "pdpc", f"{table}_fragments") == []


# ---------------------------------------------------------------------------
# search — the checklist is found under every ranking mode (EVID-1 bullet 1)
# ---------------------------------------------------------------------------


def _sql_row(row: dict, *, score: float = -5.0, total: int = 1) -> dict:
    return {**row, "_score": score, "_total": total, "_snippet": "Deemed Consent Checklist"}


def _install_sql_callback(
    httpx_mock: pytest_httpx.HTTPXMock,
    by_fts: dict[str, list[dict]],
) -> None:
    """Answer `/pdpc.json?sql=...` by the FTS table named in the SQL."""

    def _answer(request: httpx.Request) -> httpx.Response:
        sql = request.url.params["sql"]
        for fts, rows in by_fts.items():
            if f'FROM "{fts}" WHERE' in sql:
                return httpx.Response(200, json=_rows_payload(rows))
        return httpx.Response(200, json=_rows_payload([]))

    httpx_mock.add_callback(_answer, url=_sql_url_re("pdpc"), is_reusable=True)


def _install_legacy_tables(
    httpx_mock: pytest_httpx.HTTPXMock, by_table: dict[str, list[dict]]
) -> None:
    for table in ("enforcement_decisions", *_GUIDANCE_TABLES):
        httpx_mock.add_response(
            url=_table_url_re("pdpc", table),
            json=_rows_payload(by_table.get(table, [])),
            is_optional=True,
        )


async def _search_checklist(**kwargs):
    from mcp_zeeker.tools.search import search

    return await search(query=f'"{_CHECKLIST_TITLE}"', databases=["pdpc"], **kwargs)


def _assert_checklist_row(rows: list[dict], *, quoted: bool) -> dict:
    hits = [r for r in rows if r["title"] == _CHECKLIST_TITLE]
    assert len(hits) == 1, f"checklist missing from {[r['title'] for r in rows]}"
    hit = hits[0]
    assert hit["table"] == "guidance_by_topic"
    assert hit["url"] == _CHECKLIST_URL
    assert hit["date"] == "2021-02-01"
    assert _CHECKLIST_TITLE in hit["_citation"] and _CHECKLIST_URL in hit["_citation"]
    assert "PDPC" in hit["_citation"]
    # Maintainer decision (27 December 2026): the summary is shown as the row
    # holds it (this checklist's is empty upstream), with the matched-text
    # quote in the ranked modes — the same treatment as an enforcement row.
    assert hit["summary"] == _checklist_row()["summary"] == ""
    assert hit["match_context"] == ("Deemed Consent Checklist" if quoted else None)
    return hit


async def test_scoped_pdpc_search_finds_checklist_legacy(
    datasette_client, httpx_mock: pytest_httpx.HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy (anonymous `_search=`) dispatch reaches both guidance tables."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "legacy")
    httpx_mock.add_response(url=_db_url("pdpc"), json=_pdpc_summary(), is_reusable=True)
    _install_legacy_tables(httpx_mock, {"guidance_by_topic": [_checklist_row()]})

    envelope = await _search_checklist()

    _assert_checklist_row(envelope.data, quoted=False)
    totals = envelope.pagination.upstream_total_hits
    assert totals["pdpc.guidance_by_topic"] == 1
    assert totals["pdpc.regulatory_guidance"] == 0
    assert envelope.pagination.failed_tables == 0
    params = _table_requests(httpx_mock, "pdpc", "guidance_by_topic")[0].url.params
    assert "page_url" in params.get_list("_col")
    assert "summary" in params.get_list("_col")


@pytest.mark.parametrize("mode", ["bm25", "bm25_rrf"])
async def test_scoped_pdpc_search_finds_checklist_ranked(
    datasette_client,
    httpx_mock: pytest_httpx.HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """Ranked modes reach both guidance record tables, quote the matched text
    for guidance as they do for enforcement, and dispatch NO passage query
    against either guidance fragment table — while enforcement passage search
    still runs."""
    monkeypatch.setattr(config, "SEARCH_RANKING", mode)
    httpx_mock.add_response(url=_db_url("pdpc"), json=_pdpc_summary(), is_reusable=True)
    _install_sql_callback(
        httpx_mock,
        {
            "guidance_by_topic_fts": [_sql_row(_checklist_row())],
            "enforcement_decisions_fts": [_sql_row(_ENFORCEMENT_ROW, score=-1.0)],
        },
    )

    envelope = await _search_checklist()

    _assert_checklist_row(envelope.data, quoted=True)
    enforcement = [r for r in envelope.data if r["table"] == "enforcement_decisions"]
    assert enforcement and enforcement[0]["match_context"] == "Deemed Consent Checklist"
    totals = envelope.pagination.upstream_total_hits
    assert set(totals) == {
        "pdpc.enforcement_decisions",
        "pdpc.enforcement_decisions_fragments",
        "pdpc.guidance_by_topic",
        "pdpc.regulatory_guidance",
    }
    sqls = _sql_texts(httpx_mock)
    assert not [s for s in sqls if "guidance_by_topic_fragments" in s]
    assert not [s for s in sqls if "regulatory_guidance_fragments" in s]
    assert [s for s in sqls if '"enforcement_decisions_fragments_fts"' in s]
    guidance_sql = [s for s in sqls if 'FROM "guidance_by_topic_fts" WHERE' in s][0]
    enforcement_sql = [s for s in sqls if 'FROM "enforcement_decisions_fts" WHERE' in s][0]
    for sql in (guidance_sql, enforcement_sql):
        assert "snippet(" in sql
        assert '"summary"' in sql


@pytest.mark.parametrize("mode", ["legacy", "bm25", "bm25_rrf"])
async def test_missing_guidance_index_does_not_hide_the_other(
    datasette_client,
    httpx_mock: pytest_httpx.HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """With regulatory_guidance's FTS index missing upstream, the request
    still succeeds and guidance_by_topic still returns the checklist. The
    missing table is skipped before dispatch: it has no hit total, and it
    counts in failed_tables as a planned target that did not complete
    (SRCH-2) — never a silent zero."""
    monkeypatch.setattr(config, "SEARCH_RANKING", mode)
    httpx_mock.add_response(
        url=_db_url("pdpc"),
        json=_pdpc_summary(drop_fts_for={"regulatory_guidance"}),
        is_reusable=True,
    )
    if mode == "legacy":
        _install_legacy_tables(httpx_mock, {"guidance_by_topic": [_checklist_row()]})
    else:
        _install_sql_callback(httpx_mock, {"guidance_by_topic_fts": [_sql_row(_checklist_row())]})

    envelope = await _search_checklist()

    _assert_checklist_row(envelope.data, quoted=mode != "legacy")
    assert "pdpc.regulatory_guidance" not in envelope.pagination.upstream_total_hits
    assert envelope.pagination.failed_tables == 1
    assert envelope.pagination.coverage is None  # legacy call: no coverage block
    assert _table_requests(httpx_mock, "pdpc", "regulatory_guidance") == []
    assert not [s for s in _sql_texts(httpx_mock) if "regulatory_guidance" in s]


@pytest.mark.parametrize("mode", ["legacy", "bm25", "bm25_rrf"])
@pytest.mark.parametrize("blank", ["", None])
async def test_uncitable_guidance_target_fails_explicitly(
    datasette_client,
    httpx_mock: pytest_httpx.HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    blank: str | None,
) -> None:
    """A guidance hit without a page_url fails its search target (counted in
    failed_tables, absent from upstream_total_hits) instead of emitting a
    locator-less citation or vanishing silently. Other targets still answer."""
    monkeypatch.setattr(config, "SEARCH_RANKING", mode)
    httpx_mock.add_response(url=_db_url("pdpc"), json=_pdpc_summary(), is_reusable=True)
    bad = {**_checklist_row(), "page_url": blank}
    if mode == "legacy":
        _install_legacy_tables(
            httpx_mock,
            {"guidance_by_topic": [bad], "enforcement_decisions": [_ENFORCEMENT_ROW]},
        )
    else:
        _install_sql_callback(
            httpx_mock,
            {
                "guidance_by_topic_fts": [_sql_row(bad)],
                "enforcement_decisions_fts": [_sql_row(_ENFORCEMENT_ROW)],
            },
        )

    envelope = await _search_checklist()

    assert [r["table"] for r in envelope.data] == ["enforcement_decisions"]
    assert "pdpc.guidance_by_topic" not in envelope.pagination.upstream_total_hits
    assert envelope.pagination.failed_tables == 1


@pytest.mark.parametrize("mode", ["legacy", "bm25", "bm25_rrf"])
@pytest.mark.parametrize("unusable", _UNUSABLE_LOCATORS)
async def test_unusable_guidance_locator_fails_its_search_target(
    datasette_client,
    httpx_mock: pytest_httpx.HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    unusable: object,
) -> None:
    """Review comment 6: a guidance hit whose page_url is a placeholder, a
    relative link or a non-string fails its target like a blank one — no row,
    no citation ending in the placeholder, no lookup pointing back at it."""
    monkeypatch.setattr(config, "SEARCH_RANKING", mode)
    httpx_mock.add_response(url=_db_url("pdpc"), json=_pdpc_summary(), is_reusable=True)
    bad = {**_checklist_row(), "page_url": unusable}
    if mode == "legacy":
        _install_legacy_tables(
            httpx_mock,
            {"guidance_by_topic": [bad], "enforcement_decisions": [_ENFORCEMENT_ROW]},
        )
    else:
        _install_sql_callback(
            httpx_mock,
            {
                "guidance_by_topic_fts": [_sql_row(bad)],
                "enforcement_decisions_fts": [_sql_row(_ENFORCEMENT_ROW)],
            },
        )

    envelope = await _search_checklist()

    assert [r["table"] for r in envelope.data] == ["enforcement_decisions"]
    assert "pdpc.guidance_by_topic" not in envelope.pagination.upstream_total_hits
    assert envelope.pagination.failed_tables == 1
    assert str(unusable) not in envelope.model_dump_json()


@pytest.mark.parametrize("mode", ["legacy", "bm25", "bm25_rrf"])
@pytest.mark.parametrize("usable", _USABLE_LOCATORS)
async def test_usable_guidance_locator_is_searchable_as_stored(
    datasette_client,
    httpx_mock: pytest_httpx.HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    usable: str,
) -> None:
    """A link with a space in its path (real publisher data) or an upper-case
    scheme still completes its target; the value is emitted as stored."""
    monkeypatch.setattr(config, "SEARCH_RANKING", mode)
    httpx_mock.add_response(url=_db_url("pdpc"), json=_pdpc_summary(), is_reusable=True)
    row = {**_checklist_row(), "page_url": usable}
    if mode == "legacy":
        _install_legacy_tables(httpx_mock, {"guidance_by_topic": [row]})
    else:
        _install_sql_callback(httpx_mock, {"guidance_by_topic_fts": [_sql_row(row)]})

    envelope = await _search_checklist()

    hits = [r for r in envelope.data if r["table"] == "guidance_by_topic"]
    assert len(hits) == 1
    assert hits[0]["url"] == usable
    assert hits[0]["_citation"].endswith(f"— {usable}")
    assert envelope.pagination.failed_tables == 0


@pytest.mark.parametrize("unusable", ["unavailable", "/relative/link", 12345])
async def test_all_targets_unusable_locator_is_upstream_unavailable(
    datasette_client,
    httpx_mock: pytest_httpx.HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    unusable: object,
) -> None:
    """When the only planned target has an unusable locator, search raises
    upstream_unavailable — never a successful list citing a placeholder."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "legacy")
    summary = _pdpc_summary(drop_fts_for={"regulatory_guidance", "enforcement_decisions"})
    httpx_mock.add_response(url=_db_url("pdpc"), json=summary, is_reusable=True)
    _install_legacy_tables(
        httpx_mock, {"guidance_by_topic": [{**_checklist_row(), "page_url": unusable}]}
    )

    with pytest.raises(ToolError) as exc_info:
        await _search_checklist()

    assert str(exc_info.value) == "upstream_unavailable: all search targets failed"


async def test_all_targets_uncitable_is_upstream_unavailable(
    datasette_client, httpx_mock: pytest_httpx.HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the only planned target cannot be cited, search raises
    upstream_unavailable — never a successful empty list, never invalid_query."""
    monkeypatch.setattr(config, "SEARCH_RANKING", "legacy")
    summary = _pdpc_summary(drop_fts_for={"regulatory_guidance", "enforcement_decisions"})
    httpx_mock.add_response(url=_db_url("pdpc"), json=summary, is_reusable=True)
    _install_legacy_tables(
        httpx_mock, {"guidance_by_topic": [{**_checklist_row(), "page_url": ""}]}
    )

    with pytest.raises(ToolError) as exc_info:
        await _search_checklist()

    assert str(exc_info.value) == "upstream_unavailable: all search targets failed"


@pytest.mark.parametrize("mode", ["legacy", "bm25", "bm25_rrf"])
async def test_duplicate_page_url_rows_survive_search_merge(
    datasette_client,
    httpx_mock: pytest_httpx.HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """Two distinct guidance documents sharing a page_url within one table
    are both returned — URL-keyed fusion must not merge rows of one list."""
    monkeypatch.setattr(config, "SEARCH_RANKING", mode)
    httpx_mock.add_response(url=_db_url("pdpc"), json=_pdpc_summary(), is_reusable=True)
    shared = "https://www.pdpc.gov.sg/shared"
    first = {**_checklist_row(), "title": "First document", "page_url": shared}
    second = {**_checklist_row(), "title": "Second document", "page_url": shared}
    if mode == "legacy":
        _install_legacy_tables(httpx_mock, {"guidance_by_topic": [first, second]})
    else:
        _install_sql_callback(
            httpx_mock,
            {
                "guidance_by_topic_fts": [
                    _sql_row(first, score=-6.0, total=2),
                    _sql_row(second, score=-5.0, total=2),
                ]
            },
        )

    envelope = await _search_checklist()

    titles = sorted(r["title"] for r in envelope.data)
    assert titles == ["First document", "Second document"]


def test_enforcement_preview_uses_decision_date() -> None:
    """EVID-1: enforcement decisions are dated by decision_date."""
    from mcp_zeeker.core.search import resolve_preview_columns

    tables = _pdpc_summary()["tables"]
    cols = set(next(t for t in tables if t["name"] == "enforcement_decisions")["columns"])
    preview = resolve_preview_columns("pdpc", "enforcement_decisions", cols)
    assert preview is not None
    assert preview["date"] == "decision_date"
    assert preview["url"] == "decision_url"


@pytest.mark.parametrize("table", _GUIDANCE_TABLES)
def test_guidance_preview_resolves_page_url(table: str) -> None:
    """Both guidance tables resolve a preview with page_url as the URL and
    published_date as the date, and show the summary (maintainer decision of
    27 December 2026)."""
    from mcp_zeeker.core.search import resolve_preview_columns

    cols = next(t for t in _pdpc_summary()["tables"] if t["name"] == table)["columns"]
    preview = resolve_preview_columns("pdpc", table, set(cols))
    assert preview == {
        "title": "title",
        "date": "published_date",
        "summary": "summary",
        "url": "page_url",
    }


def test_page_url_is_not_a_global_preview_default() -> None:
    """page_url is mapped per table, never added to the global candidates."""
    assert "page_url" not in config.SEARCH_PREVIEW_DEFAULTS["url"]


async def test_fts_warmer_skips_guidance_passage_routes(
    datasette_client, httpx_mock: pytest_httpx.HTTPXMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The warmer follows search discovery: it warms both guidance record
    tables but neither unreviewed guidance passage route."""
    from mcp_zeeker.core.fts_warmer import select_warm_targets

    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25_rrf")
    httpx_mock.add_response(url=_db_url("pdpc"), json=_pdpc_summary(), is_reusable=True)

    tables, fragments = await select_warm_targets("pdpc")

    assert {t[0] for t in tables} == {"enforcement_decisions", *_GUIDANCE_TABLES}
    assert [f.fragment_table for f in fragments] == ["enforcement_decisions_fragments"]
