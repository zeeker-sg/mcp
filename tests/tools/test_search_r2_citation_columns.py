"""PUB-1 (second review, R10): "Keep optional hidden citation columns out of
upstream requests."

INVARIANT. Search never names a column in an upstream request — a SQL select
list or a table-API `_col` — unless that column is in the table's resolved
public columns (declared ∩ exposed upstream ∩ not hidden by configuration).

The first review fixed the preview override; the citation inputs were still
added from the template alone. With `pdpc.guidance_by_topic.published_date`
hidden, every ranking mode still asked upstream for it (the response omitted
it), so a column that disappears upstream made the whole target fail.

- an optional citation input that is not public is left out of the request;
- a mandatory locator that is not public closes the channel before dispatch;
- hidden and nonexistent produce the same upstream requests;
- the record path, the passage path and the index warmer all obey it, in
  `legacy`, `bm25` and `bm25_rrf`.
"""

from __future__ import annotations

import copy

import httpx
import pytest
import pytest_httpx

from mcp_zeeker import config
from mcp_zeeker.core.datasette_client import DatasetteClient
from tests.tools.test_guidance_citations import (
    _CHECKLIST_URL,
    _ENFORCEMENT_ROW,
    _checklist_row,
    _db_url,
    _install_legacy_tables,
    _install_sql_callback,
    _pdpc_summary,
    _search_checklist,
    _sql_row,
    datasette_client,  # noqa: F401  (fixture)
)

_MODES = ["legacy", "bm25", "bm25_rrf"]
_RANKED = ["bm25", "bm25_rrf"]
# Value served in each column under test: it must never reach a response once
# that column is not public.
_CANARY = {
    "published_date": "DATECANARY7f3a",
    "organisation": "ORGCANARY7f3a",
    "pdf_url": "https://www.pdpc.gov.sg/files/decision-PDFCANARY7f3a.pdf",
}

# (table, an OPTIONAL citation input of that table, ranking mode, channels
# still searched once the column is not public).
# - `published_date` is the guidance date preview and a citation input: the
#   record target stays open, on the table API and on the record SQL path.
# - `organisation` is in the enforcement record index, so making it
#   non-public closes the RECORD channel (a separate PUB-1 rule); the passage
#   channel stays open and covers the MaxP (passage) select list.
_OPTIONAL = [
    *[("guidance_by_topic", "published_date", mode, 1) for mode in _MODES],
    *[("enforcement_decisions", "organisation", mode, 1) for mode in _RANKED],
]
_OPTIONAL_IDS = [f"{t}.{c}-{m}" for t, c, m, _ in _OPTIONAL]


def _hide(monkeypatch: pytest.MonkeyPatch, table: str, column: str) -> None:
    monkeypatch.setattr(
        config,
        "HIDDEN_COLUMNS",
        {**config.HIDDEN_COLUMNS, f"pdpc.{table}": {column}},
    )


def _summary_without(table: str, column: str) -> dict:
    """/pdpc.json where `column` does not exist on `table` upstream."""
    payload = copy.deepcopy(_pdpc_summary())
    for t in payload["tables"]:
        if t["name"] == table:
            t["columns"] = [c for c in t["columns"] if c != column]
    return payload


def _install(httpx_mock: pytest_httpx.HTTPXMock, mode: str, summary: dict) -> None:
    """An upstream that returns every column of its rows, whatever was asked
    for — so only the REQUEST shows what the server named."""
    httpx_mock.add_response(url=_db_url("pdpc"), json=summary, is_reusable=True)
    row = {**_checklist_row(), "published_date": _CANARY["published_date"]}
    decision = {
        **_ENFORCEMENT_ROW,
        "organisation": _CANARY["organisation"],
        "pdf_url": _CANARY["pdf_url"],
    }
    if mode == "legacy":
        _install_legacy_tables(
            httpx_mock,
            {"guidance_by_topic": [row], "enforcement_decisions": [decision]},
        )
    else:
        _install_sql_callback(
            httpx_mock,
            {
                "guidance_by_topic_fts": [_sql_row(row)],
                "enforcement_decisions_fts": [_sql_row(decision)],
                "enforcement_decisions_fragments_fts": [_sql_row(decision)],
            },
        )


def _requests(httpx_mock: pytest_httpx.HTTPXMock) -> list[tuple[str, tuple]]:
    return [
        (r.url.path, tuple(sorted(r.url.params.multi_items()))) for r in httpx_mock.get_requests()
    ]


def _names(request: httpx.Request, table: str, column: str) -> bool:
    """Does this upstream request name `table.column`? Covers the record SQL
    (`"<table>"."<column>"`), the passage SQL (`p."<column>"` over a
    `JOIN "<table>" p`) and the table API (`_col=<column>`)."""
    sql = request.url.params.get("sql")
    if sql is not None:
        if f'"{table}"."{column}"' in sql:
            return True
        return f'JOIN "{table}" p ON' in sql and f'p."{column}"' in sql
    if request.url.path.endswith(f"/pdpc/{table}.json"):
        return column in request.url.params.get_list("_col")
    return False


def _targets(httpx_mock: pytest_httpx.HTTPXMock, table: str) -> list[httpx.Request]:
    """Search requests that reach `table` (record, passage or table API)."""
    out = []
    for r in httpx_mock.get_requests():
        sql = r.url.params.get("sql", "")
        if r.url.path.endswith(f"/pdpc/{table}.json") or f'"{table}"' in sql:
            out.append(r)
    return out


# ---------------------------------------------------------------------------
# An optional citation input that is not public is never requested
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("table", "column", "mode", "channels"), _OPTIONAL, ids=_OPTIONAL_IDS)
async def test_hidden_optional_citation_input_is_not_requested(
    datasette_client,  # noqa: F811
    httpx_mock: pytest_httpx.HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    table: str,
    column: str,
    mode: str,
    channels: int,
) -> None:
    """Invariant: no upstream request names a column outside the resolved
    public columns. The reviewer's case (`published_date` hidden) and its
    sibling on a table with a passage route, in all three ranking modes."""
    monkeypatch.setattr(config, "SEARCH_RANKING", mode)
    _hide(monkeypatch, table, column)
    _install(httpx_mock, mode, _pdpc_summary())

    envelope = await _search_checklist()

    reached = _targets(httpx_mock, table)
    assert len(reached) == channels, "the target is still searched (the column is optional)"
    assert not [r for r in reached if _names(r, table, column)]
    # The row is still served and cited by its locator.
    hits = [r for r in envelope.data if r["table"] == table]
    assert hits and all(h["url"] for h in hits)
    assert _CANARY[column] not in envelope.model_dump_json()


@pytest.mark.parametrize(("table", "column", "mode", "channels"), _OPTIONAL, ids=_OPTIONAL_IDS)
async def test_hidden_and_nonexistent_citation_input_send_the_same_requests(
    datasette_client,  # noqa: F811
    httpx_mock: pytest_httpx.HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    table: str,
    column: str,
    mode: str,
    channels: int,
) -> None:
    """Invariant: hidden and nonexistent are indistinguishable, including in
    the set of upstream requests (path and every parameter, SQL text
    included) — and neither set names the column."""
    monkeypatch.setattr(config, "SEARCH_RANKING", mode)

    # (a) nonexistent upstream, nothing hidden
    _install(httpx_mock, mode, _summary_without(table, column))
    missing = await _search_checklist()
    missing_requests = _requests(httpx_mock)
    assert len(_targets(httpx_mock, table)) == channels
    assert not [r for r in httpx_mock.get_requests() if _names(r, table, column)]

    # (b) present upstream, hidden by configuration
    httpx_mock.reset()
    async with httpx.AsyncClient(base_url=config.UPSTREAM_URL) as http:
        token = DatasetteClient.bind(DatasetteClient(http))
        try:
            _hide(monkeypatch, table, column)
            _install(httpx_mock, mode, _pdpc_summary())
            hidden = await _search_checklist()
        finally:
            DatasetteClient.reset(token)

    assert _requests(httpx_mock) == missing_requests
    assert hidden.data == missing.data
    assert hidden.pagination == missing.pagination
    assert _CANARY[column] not in hidden.model_dump_json() + missing.model_dump_json()


@pytest.mark.parametrize("mode", _MODES)
async def test_public_citation_inputs_are_still_requested(
    datasette_client,  # noqa: F811
    httpx_mock: pytest_httpx.HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """The control: with nothing hidden, the citation inputs the preview does
    not carry are still fetched, so the citation is complete."""
    monkeypatch.setattr(config, "SEARCH_RANKING", mode)
    _install(httpx_mock, mode, _pdpc_summary())

    envelope = await _search_checklist()

    for r in _targets(httpx_mock, "enforcement_decisions"):
        assert _names(r, "enforcement_decisions", "organisation")
    hit = next(r for r in envelope.data if r["table"] == "enforcement_decisions")
    assert _CANARY["organisation"] in hit["_citation"]


# ---------------------------------------------------------------------------
# A mandatory locator that is not public closes the channel before dispatch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("how", ["hidden", "nonexistent"])
async def test_locator_not_public_is_skipped_even_when_the_preview_url_resolves(
    datasette_client,  # noqa: F811
    httpx_mock: pytest_httpx.HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    how: str,
) -> None:
    """Invariant: a table whose declared locator is not a public column is
    never dispatched — it is not dispatched to fail afterwards as uncitable,
    and the locator is not named upstream. Here the preview URL still
    resolves (from `decision_url`) while the declared locator is another,
    non-public column: the one case the preview check alone does not cover."""
    monkeypatch.setattr(config, "SEARCH_RANKING", mode)
    monkeypatch.setattr(
        config,
        "CITATION_LOCATOR_COLUMNS",
        {**config.CITATION_LOCATOR_COLUMNS, ("pdpc", "enforcement_decisions"): "pdf_url"},
    )
    if how == "hidden":
        _hide(monkeypatch, "enforcement_decisions", "pdf_url")
        summary = _pdpc_summary()
    else:
        summary = _summary_without("enforcement_decisions", "pdf_url")
    _install(httpx_mock, mode, summary)

    envelope = await _search_checklist()

    assert _targets(httpx_mock, "enforcement_decisions") == []
    assert [r["table"] for r in envelope.data] == ["guidance_by_topic"]
    assert "pdpc.enforcement_decisions" not in envelope.pagination.upstream_total_hits
    assert envelope.data[0]["url"] == _CHECKLIST_URL
    assert _CANARY["pdf_url"] not in envelope.model_dump_json()


def test_resolver_requires_the_declared_locator(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_zeeker.core.search import resolve_preview_columns

    monkeypatch.setattr(
        config,
        "CITATION_LOCATOR_COLUMNS",
        {**config.CITATION_LOCATOR_COLUMNS, ("db", "t"): "source_url"},
    )
    # `url` resolves the preview; the declared locator `source_url` is absent.
    assert resolve_preview_columns("db", "t", {"title", "url"}) is None
    preview = resolve_preview_columns("db", "t", {"title", "url", "source_url"})
    assert preview is not None and preview["url"] == "source_url"
    # No declared locator: unchanged.
    assert resolve_preview_columns("db", "other", {"title", "url"}) is not None


# ---------------------------------------------------------------------------
# The select-list helper and the warmer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("missing", ["published_date", "title", None])
def test_select_list_is_confined_to_the_resolved_public_columns(missing: str | None) -> None:
    """A resolved preview carries the public columns it was resolved against;
    the select list (preview columns + citation inputs) never leaves them."""
    from mcp_zeeker.core.search import _search_select_columns, resolve_preview_columns

    public = {"title", "topic", "published_date", "page_url", "pdf_url"} - {missing}
    preview = resolve_preview_columns("pdpc", "guidance_by_topic", public)
    if missing == "title":
        assert preview is None  # a required preview column: no target at all
        return
    assert preview is not None
    selected = _search_select_columns("pdpc", "guidance_by_topic", preview)
    assert set(selected) <= public
    assert "page_url" in selected and "title" in selected
    assert ("published_date" in selected) == (missing is None)


def test_select_list_without_a_resolved_preview_uses_config_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller holding a plain mapping (no upstream resolution) still never
    selects a column that configuration hides, or one of an undeclared table."""
    from mcp_zeeker.core.search import _search_select_columns

    plain = {"title": "title", "date": None, "summary": None, "url": "page_url"}
    assert "published_date" in _search_select_columns("pdpc", "guidance_by_topic", plain)
    _hide(monkeypatch, "guidance_by_topic", "published_date")
    assert "published_date" not in _search_select_columns("pdpc", "guidance_by_topic", plain)
    assert _search_select_columns("pdpc", "no_such_table", {"title": "title", "url": "u"}) == [
        "title",
        "u",
    ]


@pytest.mark.parametrize(("table", "column", "mode", "channels"), _OPTIONAL, ids=_OPTIONAL_IDS)
async def test_index_warmer_obeys_the_same_rule(
    datasette_client,  # noqa: F811
    httpx_mock: pytest_httpx.HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    table: str,
    column: str,
    mode: str,
    channels: int,
) -> None:
    """The warmer replays the production queries: it must not name a
    non-public column upstream either."""
    from mcp_zeeker.core.fts_warmer import FtsWarmer

    monkeypatch.setattr(config, "ALLOWED_DATABASES", ("pdpc",))
    monkeypatch.setattr(config, "SEARCH_RANKING", mode)
    _hide(monkeypatch, table, column)
    _install(httpx_mock, mode, _pdpc_summary())

    result = await FtsWarmer().warm_once()

    assert result and set(result.values()) == {"ok"}
    reached = _targets(httpx_mock, table)
    assert len(reached) == channels
    assert not [r for r in reached if _names(r, table, column)]
