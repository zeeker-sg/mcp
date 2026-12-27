"""PUB-1 (review comment 2): a search preview override follows the same field
restrictions as every other read.

`resolve_preview_columns` used to take a table's preview overrides verbatim,
so an override naming a field that the resolved public column set excludes
(hidden by configuration, or absent upstream) was still selected, returned in
`url` and rendered into the citation. Overrides are now checked against the
public columns and the heavy-field policy:

- an unavailable optional field (date, summary) is suppressed;
- an unavailable required field (title, the url locator) makes the preview
  unresolvable, so the target is not dispatched at all;
- hidden and nonexistent behave identically, with the same upstream requests.
"""

from __future__ import annotations

import copy

import httpx
import pytest
import pytest_httpx

from mcp_zeeker import config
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
_DATE = "2021-02-01"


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
    """An upstream that WOULD return the checklist row, page_url included, to
    any request that asks for it."""
    httpx_mock.add_response(url=_db_url("pdpc"), json=summary, is_reusable=True)
    row = _checklist_row()
    if mode == "legacy":
        _install_legacy_tables(
            httpx_mock,
            {"guidance_by_topic": [row], "enforcement_decisions": [_ENFORCEMENT_ROW]},
        )
    else:
        _install_sql_callback(
            httpx_mock,
            {
                "guidance_by_topic_fts": [_sql_row(row)],
                "enforcement_decisions_fts": [_sql_row(_ENFORCEMENT_ROW)],
            },
        )


def _requests(httpx_mock: pytest_httpx.HTTPXMock) -> list[tuple[str, tuple]]:
    return [
        (r.url.path, tuple(sorted(r.url.params.multi_items()))) for r in httpx_mock.get_requests()
    ]


def _touches_guidance_by_topic(request: httpx.Request) -> bool:
    return request.url.path.endswith("/pdpc/guidance_by_topic.json") or (
        '"guidance_by_topic' in request.url.params.get("sql", "")
    )


# ---------------------------------------------------------------------------
# The required locator
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", _MODES)
async def test_hidden_locator_override_is_never_returned(
    datasette_client,  # noqa: F811
    httpx_mock: pytest_httpx.HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """With `pdpc.guidance_by_topic.page_url` hidden, no ranking mode returns
    its value — not in `url`, not in `_citation`, nowhere in the response —
    and the target is not dispatched (no request names the table)."""
    monkeypatch.setattr(config, "SEARCH_RANKING", mode)
    _hide(monkeypatch, "guidance_by_topic", "page_url")
    _install(httpx_mock, mode, _pdpc_summary())

    envelope = await _search_checklist()

    body = envelope.model_dump_json()
    assert _CHECKLIST_URL not in body
    assert "page_url" not in body
    assert [r["table"] for r in envelope.data] == ["enforcement_decisions"]
    assert "pdpc.guidance_by_topic" not in envelope.pagination.upstream_total_hits
    assert not [r for r in httpx_mock.get_requests() if _touches_guidance_by_topic(r)]


@pytest.mark.parametrize("mode", _MODES)
async def test_hidden_and_nonexistent_locator_send_the_same_requests(
    datasette_client,  # noqa: F811
    httpx_mock: pytest_httpx.HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """A locator hidden by configuration and one that does not exist upstream
    are indistinguishable: same response rows, same upstream requests."""
    from mcp_zeeker.core.datasette_client import DatasetteClient

    monkeypatch.setattr(config, "SEARCH_RANKING", mode)

    # (a) nonexistent upstream, nothing hidden
    _install(httpx_mock, mode, _summary_without("guidance_by_topic", "page_url"))
    missing = await _search_checklist()
    missing_requests = _requests(httpx_mock)

    # (b) present upstream, hidden by configuration
    httpx_mock.reset()
    async with httpx.AsyncClient(base_url=config.UPSTREAM_URL) as http:
        token = DatasetteClient.bind(DatasetteClient(http))
        try:
            _hide(monkeypatch, "guidance_by_topic", "page_url")
            _install(httpx_mock, mode, _pdpc_summary())
            hidden = await _search_checklist()
        finally:
            DatasetteClient.reset(token)
    hidden_requests = _requests(httpx_mock)

    assert hidden_requests == missing_requests
    assert hidden.data == missing.data
    assert hidden.pagination == missing.pagination
    assert _CHECKLIST_URL not in hidden.model_dump_json()


# ---------------------------------------------------------------------------
# An optional field
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", _MODES)
async def test_hidden_optional_override_is_suppressed(
    datasette_client,  # noqa: F811
    httpx_mock: pytest_httpx.HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """A hidden `published_date` (the guidance `date` override) is suppressed:
    the row is still returned and cited by its locator, `date` is null and the
    value appears nowhere in the response."""
    monkeypatch.setattr(config, "SEARCH_RANKING", mode)
    _hide(monkeypatch, "guidance_by_topic", "published_date")
    _install(httpx_mock, mode, _pdpc_summary())
    assert _checklist_row()["published_date"] == _DATE

    envelope = await _search_checklist()

    hits = [r for r in envelope.data if r["table"] == "guidance_by_topic"]
    assert len(hits) == 1
    assert hits[0]["date"] is None
    assert hits[0]["url"] == _CHECKLIST_URL
    assert hits[0]["_citation"].endswith(f"— {_CHECKLIST_URL}")
    assert _DATE not in envelope.model_dump_json().replace(_ENFORCEMENT_ROW["decision_date"], "")


# ---------------------------------------------------------------------------
# The resolver
# ---------------------------------------------------------------------------

_GUIDANCE_COLUMNS = {"title", "topic", "published_date", "page_url", "pdf_url", "summary"}


@pytest.mark.parametrize("table", ["guidance_by_topic", "regulatory_guidance"])
def test_resolver_drops_the_table_when_the_locator_override_is_unavailable(table: str) -> None:
    from mcp_zeeker.core.search import resolve_preview_columns

    assert resolve_preview_columns("pdpc", table, _GUIDANCE_COLUMNS - {"page_url"}) is None


@pytest.mark.parametrize("table", ["guidance_by_topic", "regulatory_guidance"])
def test_resolver_suppresses_an_unavailable_optional_override(table: str) -> None:
    from mcp_zeeker.core.search import resolve_preview_columns

    preview = resolve_preview_columns("pdpc", table, _GUIDANCE_COLUMNS - {"published_date"})
    assert preview == {"title": "title", "date": None, "summary": "summary", "url": "page_url"}
    # The summary override is optional too: unavailable upstream, it is suppressed.
    preview = resolve_preview_columns("pdpc", table, _GUIDANCE_COLUMNS - {"summary"})
    assert preview == {
        "title": "title",
        "date": "published_date",
        "summary": None,
        "url": "page_url",
    }


def test_resolver_never_falls_back_past_an_unavailable_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unavailable override is suppressed, not replaced by a default
    candidate: the reviewed mapping names ONE column for the field."""
    from mcp_zeeker.core.search import resolve_preview_columns

    monkeypatch.setitem(config.SEARCH_PREVIEW_OVERRIDES, "db.t", {"summary": "reviewed_abstract"})
    preview = resolve_preview_columns("db", "t", {"title", "url", "summary"})
    assert preview == {"title": "title", "date": None, "summary": None, "url": "url"}


def test_resolver_rejects_a_heavy_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """The heavy-field policy applies to overrides too: a heavy column named
    by an override is suppressed (optional) or drops the table (required)."""
    from mcp_zeeker.core.search import resolve_preview_columns

    heavy = next(iter(config.HEAVY_COLUMNS - {"_policy"}))
    available = {"title", "url", heavy}
    monkeypatch.setitem(config.SEARCH_PREVIEW_OVERRIDES, "db.t", {"summary": heavy})
    preview = resolve_preview_columns("db", "t", available)
    assert preview is not None and preview["summary"] is None

    monkeypatch.setitem(config.SEARCH_PREVIEW_OVERRIDES, "db.t", {"title": heavy})
    assert resolve_preview_columns("db", "t", available) is None


def test_resolver_keeps_an_available_override_and_an_explicit_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_zeeker.core.search import resolve_preview_columns

    monkeypatch.setitem(
        config.SEARCH_PREVIEW_OVERRIDES, "db.t", {"title": "headline", "summary": None}
    )
    preview = resolve_preview_columns("db", "t", {"headline", "title", "url", "summary"})
    assert preview == {"title": "headline", "date": None, "summary": None, "url": "url"}


# ---------------------------------------------------------------------------
# Coverage (SRCH-2): the target that is not dispatched is REPORTED as skipped
# ---------------------------------------------------------------------------


@pytest.mark.strict_fts_index
@pytest.mark.parametrize("mode", _MODES)
async def test_hidden_locator_target_is_reported_as_skipped(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """With coverage, a target whose locator override is not public is a
    pre-dispatch skip (`preview_unresolvable`) — never a completed zero and
    never a silent omission. Its `next` is `retry_later`: without a public
    locator `query_table` cannot return a citable row either (second review,
    R04 — tests/tools/test_search_r2_fallback.py). Hidden by configuration and
    absent upstream give the same block and the same upstream requests, and
    the locator values appear nowhere in the response."""
    from tests.perf.catalog_upstream import RECORD, CatalogUpstream, catalog_env
    from tests.perf.harness import freeze_retrieved_at

    monkeypatch.setattr(config, "SEARCH_RANKING", mode)
    freeze_retrieved_at(monkeypatch)
    arguments = {"query": "retention", "collections": ["guidance"]}

    missing_upstream = CatalogUpstream()
    missing_upstream.drop_column("pdpc", "guidance_by_topic", "page_url")
    async with catalog_env(missing_upstream) as env:
        missing = await env.client.call_tool("search", arguments)

    _hide(monkeypatch, "guidance_by_topic", "page_url")
    hidden_upstream = CatalogUpstream()
    async with catalog_env(hidden_upstream) as env:
        hidden = await env.client.call_tool("search", arguments)
        hidden_dispatched = hidden_upstream.dispatched()
        legacy = await env.client.call_tool("search", {"query": "retention", "databases": ["pdpc"]})

    assert hidden.structured_content == missing.structured_content
    assert hidden_dispatched == missing_upstream.dispatched()
    assert ("pdpc", "guidance_by_topic", RECORD) not in hidden_upstream.dispatched()
    pagination = hidden.structured_content["pagination"]
    coverage = pagination["coverage"]
    gap = next(t for t in coverage["targets"] if t["table"] == "guidance_by_topic")
    assert gap == {
        "collection": "guidance",
        "table": "guidance_by_topic",
        "channel": "record",
        "status": "skipped",
        "reason": "preview_unresolvable",
        "next": "retry_later",
    }
    assert coverage["query_status"] == "partial"
    assert pagination["failed_tables"] == 1
    assert "pdpc.guidance_by_topic" not in pagination["upstream_total_hits"]
    for response in (hidden, legacy):
        text = response.content[0].text
        assert "https://example.test/pdpc/guidance_by_topic/" not in text
        assert {r["table"] for r in response.structured_content["data"]} >= {"regulatory_guidance"}
        assert "guidance_by_topic" not in {r["table"] for r in response.structured_content["data"]}
    # The legacy response reports the same gap the only way it can.
    assert "coverage" not in legacy.structured_content["pagination"]
    assert legacy.structured_content["pagination"]["failed_tables"] == 1


# ---------------------------------------------------------------------------
# Evidence labels (EVID-1): coverage-enabled rows add `lookup`
# ---------------------------------------------------------------------------


def _lookup_values(row: dict) -> list[str]:
    """Every string a row's `lookup` carries (publisher link, fetch url,
    filter columns and values)."""
    lookup = row.get("lookup") or {}
    out = [v for v in lookup.values() if isinstance(v, str)]
    arguments = lookup.get("arguments") or {}
    out += [v for v in arguments.values() if isinstance(v, str)]
    for f in arguments.get("filters") or []:
        out += [str(f.get("column")), str(f.get("value"))]
    return out


@pytest.mark.strict_fts_index
@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize(
    "scope",
    [{"collections": ["guidance"]}, {"databases": ["pdpc"], "include_coverage": True}],
    ids=["collection", "database-coverage"],
)
async def test_hidden_locator_never_reaches_a_lookup(
    monkeypatch: pytest.MonkeyPatch, mode: str, scope: dict
) -> None:
    """`lookup.publisher_url`, the fetch url and the query_table filter of a
    coverage-enabled row come from the same checked preview resolution as
    `url`: with `guidance_by_topic.page_url` hidden there is no such row, and
    no lookup anywhere names the hidden column or carries one of its values.
    Hidden and nonexistent are the same response."""
    from tests.perf.catalog_upstream import CatalogUpstream, catalog_env
    from tests.perf.harness import freeze_retrieved_at

    monkeypatch.setattr(config, "SEARCH_RANKING", mode)
    freeze_retrieved_at(monkeypatch)
    arguments = {"query": "retention", **scope}

    missing_upstream = CatalogUpstream()
    missing_upstream.drop_column("pdpc", "guidance_by_topic", "page_url")
    async with catalog_env(missing_upstream) as env:
        missing = await env.client.call_tool("search", arguments)

    _hide(monkeypatch, "guidance_by_topic", "page_url")
    hidden_upstream = CatalogUpstream()
    async with catalog_env(hidden_upstream) as env:
        hidden = await env.client.call_tool("search", arguments)

    assert hidden.structured_content == missing.structured_content
    assert hidden_upstream.dispatched() == missing_upstream.dispatched()
    rows = hidden.structured_content["data"]
    assert rows and all("lookup" in r for r in rows), "coverage-enabled rows carry a lookup"
    assert "guidance_by_topic" not in {r["table"] for r in rows}
    hidden_values = "https://example.test/pdpc/guidance_by_topic/"
    assert hidden_values not in hidden.content[0].text
    for row in rows:
        values = _lookup_values(row)
        assert not [v for v in values if v.startswith(hidden_values)]
        if row["table"] == "regulatory_guidance":
            # The sibling table's own locator is public and is what its
            # lookup names — the same value the row shows as `url`.
            assert row["url"] in values
    gap = next(
        t
        for t in hidden.structured_content["pagination"]["coverage"]["targets"]
        if t["table"] == "guidance_by_topic"
    )
    assert (gap["status"], gap["reason"], gap["next"]) == (
        "skipped",
        "preview_unresolvable",
        "retry_later",
    )


def test_lookup_of_a_table_without_a_public_locator_names_no_column() -> None:
    """The label resolution itself: when the locator is not in the resolved
    public columns the lookup never names it as a filter column."""
    from mcp_zeeker.core.config_lookup import public_surface
    from mcp_zeeker.core.evidence import LookupRoute, table_labels
    from tests.perf.catalog_upstream import CatalogUpstream

    upstream = CatalogUpstream()
    upstream.drop_column("pdpc", "guidance_by_topic", "page_url")
    from mcp_zeeker.core.datasette_client import DatabaseSummary

    summary = DatabaseSummary.model_validate(upstream.schema["pdpc"])
    public = public_surface("pdpc", summary).get("guidance_by_topic")
    assert public is not None and "page_url" not in public.column_set
    labels = table_labels("pdpc", "guidance_by_topic", public)
    assert labels.route is LookupRoute.PUBLISHER
    assert "page_url" not in str(labels.lookup("https://example.test/x"))


def test_judgment_issues_preview_no_longer_carries_the_holding() -> None:
    """The one reviewed override that names a heavy field: the
    `sg-law-cookies.judgment_issues` preview maps `summary` to `holding`.
    Under the heavy-field policy it resolves to `summary: null` (before this
    fix the search preview returned the holding text in every mode). Title
    and locator are unaffected, so the table is still searched."""
    from mcp_zeeker.core.search import resolve_preview_columns

    assert config.SEARCH_PREVIEW_OVERRIDES["sg-law-cookies.judgment_issues"]["summary"] == (
        "holding"
    )
    assert "holding" in config.HEAVY_COLUMNS
    columns = {
        "id",
        "judgment_id",
        "citation",
        "court",
        "issue_index",
        "question",
        "holding",
        "reasoning",
        "concepts",
        "date",
        "source_url",
    } - config.HIDDEN_COLUMNS.get("sg-law-cookies.judgment_issues", set())
    preview = resolve_preview_columns("sg-law-cookies", "judgment_issues", columns)
    assert preview == {"title": "question", "date": "date", "summary": None, "url": "source_url"}
