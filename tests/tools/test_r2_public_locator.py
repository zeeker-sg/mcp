"""R04 (second review, retrieval half): the citation guard checks the values
the caller will actually receive.

Invariant: a row of a table with a declared source locator is emitted only
when the locator column is one of the table's resolved public columns AND its
public value passes `locator_url_usable` — the same public field values the
`_citation` is rendered from. A locator value upstream returns for a column
that is hidden or absent from the public schema never satisfies the guard;
such a row is uncitable (`upstream_unavailable`), never a citation ending in
a bare dash.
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

UNAVAILABLE = "upstream_unavailable: upstream call failed"
DB, TABLE = "pdpc", "guidance_by_topic"
_FIXTURES = Path(__file__).parent.parent / "fixtures" / "datasette"
PAGE_URL = "https://www.pdpc.gov.sg/organisations/resources/guidance/deemed-consent"
FULL_ROW = {
    "title": "Deemed Consent Checklist",
    "topic": "Publications",
    "published_date": "2021-02-01",
    "page_url": PAGE_URL,
    "pdf_url": "https://www.pdpc.gov.sg/-/media/files/checklist.pdf",
    "summary": "A checklist.",
    # An extra URL-looking column a misbehaving upstream might add.
    "url": "https://www.pdpc.gov.sg/extra",
}


def _base() -> str:
    return config.UPSTREAM_URL.rstrip("/")


def _summary(*, drop: tuple[str, ...] = ()) -> dict:
    payload = copy.deepcopy(
        json.loads((_FIXTURES / "database_metadata/pdpc__guidance.json").read_text())
    )
    for t in payload["tables"]:
        if t["name"] == TABLE:
            t["columns"] = [c for c in t["columns"] if c not in drop]
    return payload


@pytest.fixture
async def clients():
    async with httpx.AsyncClient(base_url=config.UPSTREAM_URL) as http:
        dc_token = DatasetteClient.bind(DatasetteClient(http))
        mc_token = MetadataCache.bind(MetadataCache(http, config.UPSTREAM_URL, ttl=0))
        try:
            yield
        finally:
            MetadataCache.reset(mc_token)
            MetadataCache.clear_singleton()
            DatasetteClient.reset(dc_token)


def _bind(httpx_mock: pytest_httpx.HTTPXMock, *, drop: tuple[str, ...] = ()) -> None:
    httpx_mock.add_response(
        url=f"{config.UPSTREAM_URL}/-/metadata.json",
        json={"databases": {}},
        is_reusable=True,
        is_optional=True,
    )
    httpx_mock.add_response(url=f"{_base()}/{DB}.json", json=_summary(drop=drop), is_reusable=True)
    httpx_mock.add_response(
        url=f"{_base()}/{DB}/_zeeker_schemas.json",
        json={"columns": ["resource_name", "column_definitions"], "rows": []},
        is_reusable=True,
        is_optional=True,
    )


def _answer(httpx_mock: pytest_httpx.HTTPXMock, row: dict) -> None:
    """Upstream ignores `_col` and returns every column the row holds."""
    httpx_mock.add_response(
        url=re.compile(rf"^{re.escape(_base())}/{DB}/{TABLE}\.json(\?.*)?$"),
        json={"rows": [row], "columns": list(row), "next": None, "truncated": False},
        is_reusable=True,
    )


PROJECTIONS = [None, ["title"], ["title", "topic"]]


@pytest.mark.parametrize("columns", PROJECTIONS)
async def test_hidden_locator_returned_anyway_is_uncitable(
    clients, httpx_mock: pytest_httpx.HTTPXMock, monkeypatch, columns
) -> None:
    """Invariant (R04): the locator column is hidden, upstream returns it
    anyway; the guard must not accept a value the caller never receives."""
    from mcp_zeeker.tools.retrieval import query_table

    monkeypatch.setitem(config.HIDDEN_COLUMNS, f"{DB}.{TABLE}", {"page_url"})
    _bind(httpx_mock)
    _answer(httpx_mock, FULL_ROW)
    with pytest.raises(ToolError) as exc:
        await query_table(database=DB, table=TABLE, columns=columns)
    assert str(exc.value) == UNAVAILABLE


@pytest.mark.parametrize("columns", PROJECTIONS)
async def test_locator_absent_from_schema_is_uncitable(
    clients, httpx_mock: pytest_httpx.HTTPXMock, columns
) -> None:
    """Invariant (R04): the locator is not in the upstream schema (so not a
    public column) but appears in the row; still uncitable."""
    from mcp_zeeker.tools.retrieval import query_table

    _bind(httpx_mock, drop=("page_url",))
    _answer(httpx_mock, FULL_ROW)
    with pytest.raises(ToolError) as exc:
        await query_table(database=DB, table=TABLE, columns=columns)
    assert str(exc.value) == UNAVAILABLE


@pytest.mark.parametrize("columns", PROJECTIONS)
async def test_locator_absent_from_row_is_uncitable(
    clients, httpx_mock: pytest_httpx.HTTPXMock, columns
) -> None:
    """Sibling: public locator column, but the row lacks it (an extra
    URL-looking column does not stand in for it)."""
    from mcp_zeeker.tools.retrieval import query_table

    _bind(httpx_mock)
    _answer(httpx_mock, {k: v for k, v in FULL_ROW.items() if k != "page_url"})
    with pytest.raises(ToolError) as exc:
        await query_table(database=DB, table=TABLE, columns=columns)
    assert str(exc.value) == UNAVAILABLE


@pytest.mark.parametrize("columns", PROJECTIONS)
async def test_public_locator_cites_under_any_projection(
    clients, httpx_mock: pytest_httpx.HTTPXMock, columns
) -> None:
    """Control: a public, usable locator cites the row even when the caller's
    projection omits it (`columns=["title"]`); it is fetched internally and
    not added to the row."""
    from mcp_zeeker.tools.retrieval import query_table

    _bind(httpx_mock)
    _answer(httpx_mock, FULL_ROW)
    envelope = await query_table(database=DB, table=TABLE, columns=columns)
    row = envelope.data[0]
    assert row["_citation"].endswith(f"— {PAGE_URL}")
    if columns is not None:
        assert "page_url" not in row


async def test_no_citation_ends_in_a_bare_dash(
    clients, httpx_mock: pytest_httpx.HTTPXMock, monkeypatch
) -> None:
    """The reviewer's case (page_url hidden, title-only projection, extra URL
    column) never yields a citation ending in "— "."""
    from mcp_zeeker.tools.retrieval import query_table

    monkeypatch.setitem(config.HIDDEN_COLUMNS, f"{DB}.{TABLE}", {"page_url"})
    _bind(httpx_mock)
    _answer(httpx_mock, FULL_ROW)
    try:
        envelope = await query_table(database=DB, table=TABLE, columns=["title"])
    except ToolError as exc:
        assert str(exc.value) == UNAVAILABLE
    else:  # pragma: no cover - the defect
        assert all(not r["_citation"].rstrip().endswith("—") for r in envelope.data)
        raise AssertionError("expected the uncitable row to fail the call")
