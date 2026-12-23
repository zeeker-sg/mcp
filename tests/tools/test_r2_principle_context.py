"""R07 (second review): keep provenance and caution with every principle.

Invariant: a `key_principle` is never returned without both its `source` and
its `caution`, each public, present and non-blank. When either cannot be
provided — the column is not public, or a returned row lacks the value — the
call fails with `upstream_unavailable` (fixed literal) instead of returning
the principle alone. `query_table` is the only route that can return a
principle: it is heavy (so `fetch` strips it) and the table is not searchable.
"""

from __future__ import annotations

import re

import httpx
import pytest
import pytest_httpx
from fastmcp.exceptions import ToolError

from mcp_zeeker import config
from mcp_zeeker.core.datasette_client import DatasetteClient
from mcp_zeeker.core.metadata_cache import MetadataCache

UNAVAILABLE = "upstream_unavailable: upstream call failed"
DB, TABLE = "zeeker-judgements", "citation_principles"
STUB = {
    "cited_case": "Foo v Bar",
    "citing_citation": "[2026] SGCA 1",
    "paragraph_number": "4",
    "source_url": "https://elit.example.test/citing-case",
    "source": "sg-legalcite",
    "caution": "Unverified benchmark annotation.",
    "key_principle": "Synthetic annotation.",
}
PROJECTIONS = [
    ["key_principle"],
    ["cited_case", "key_principle"],
    ["key_principle", "source", "caution"],
]


def _base() -> str:
    return config.UPSTREAM_URL.rstrip("/")


def _table_url_re() -> re.Pattern[str]:
    return re.compile(rf"^{re.escape(_base())}/{re.escape(DB)}/{re.escape(TABLE)}\.json(\?.*)?$")


def _bind(httpx_mock: pytest_httpx.HTTPXMock, columns: list[str]) -> None:
    httpx_mock.add_response(
        url=f"{config.UPSTREAM_URL}/-/metadata.json",
        json={"databases": {}},
        is_reusable=True,
        is_optional=True,
    )
    httpx_mock.add_response(
        url=f"{_base()}/{DB}.json",
        json={
            "tables": [
                {
                    "name": TABLE,
                    "hidden": False,
                    "count": 1,
                    "columns": columns,
                    "primary_keys": [],
                    "fts_table": None,
                }
            ]
        },
        is_reusable=True,
    )
    httpx_mock.add_response(
        url=f"{_base()}/{DB}/_zeeker_schemas.json",
        json={"columns": ["resource_name", "column_definitions"], "rows": []},
        is_reusable=True,
        is_optional=True,
    )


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


def _project(row: dict):
    """Answer with exactly the projected columns the row holds."""

    def respond(request: httpx.Request) -> httpx.Response:
        selected = request.url.params.get_list("_col")
        return httpx.Response(
            200,
            json={
                "rows": [{c: row[c] for c in selected if c in row}],
                "columns": selected,
                "next": None,
                "truncated": False,
            },
        )

    return respond


def _table_reads(httpx_mock: pytest_httpx.HTTPXMock) -> int:
    return sum(1 for r in httpx_mock.get_requests() if r.url.path == f"/{DB}/{TABLE}.json")


@pytest.mark.parametrize("columns", PROJECTIONS)
@pytest.mark.parametrize("companion", ["source", "caution"])
async def test_missing_companion_column_fails_before_reading(
    clients, httpx_mock: pytest_httpx.HTTPXMock, companion: str, columns: list[str]
) -> None:
    """Invariant (R07), missing column: the companion is not a public column,
    so no principle can be returned with it — the call fails, unread."""
    from mcp_zeeker.tools.retrieval import query_table

    present = [c for c in STUB if c != companion]
    _bind(httpx_mock, present)
    httpx_mock.add_callback(_project(STUB), url=_table_url_re(), is_optional=True)
    args_columns = [c for c in columns if c != companion]
    with pytest.raises(ToolError) as exc:
        await query_table(database=DB, table=TABLE, columns=args_columns)
    assert str(exc.value) == UNAVAILABLE
    assert _table_reads(httpx_mock) == 0


@pytest.mark.parametrize("columns", PROJECTIONS)
@pytest.mark.parametrize("companion", ["source", "caution"])
@pytest.mark.parametrize("value", ["<absent>", None, "", "   ", 7, ["x"], {"v": "x"}, True])
async def test_row_missing_companion_value_fails(
    clients,
    httpx_mock: pytest_httpx.HTTPXMock,
    companion: str,
    columns: list[str],
    value: object,
) -> None:
    """Invariant (R07), missing value or wrong type: a returned row without a
    present, non-blank text companion value fails the call instead of
    returning the principle without it (a number, list, object or bool is
    not a provenance or caution text)."""
    from mcp_zeeker.tools.retrieval import query_table

    _bind(httpx_mock, list(STUB))
    row = dict(STUB)
    if value == "<absent>":
        del row[companion]
    else:
        row[companion] = value
    httpx_mock.add_callback(_project(row), url=_table_url_re())
    with pytest.raises(ToolError) as exc:
        await query_table(database=DB, table=TABLE, columns=columns)
    assert str(exc.value) == UNAVAILABLE


@pytest.mark.parametrize("columns", PROJECTIONS)
async def test_principle_returned_with_both_companions(
    clients, httpx_mock: pytest_httpx.HTTPXMock, columns: list[str]
) -> None:
    """Control: with both companions public and present the principle is
    returned beside them, however narrow the projection."""
    from mcp_zeeker.tools.retrieval import query_table

    _bind(httpx_mock, list(STUB))
    httpx_mock.add_callback(_project(STUB), url=_table_url_re())
    envelope = await query_table(database=DB, table=TABLE, columns=columns)
    row = envelope.data[0]
    assert row["retrieved_content"]["key_principle"] == STUB["key_principle"]
    assert row["source"] == STUB["source"]
    assert row["caution"] == STUB["caution"]


@pytest.mark.parametrize("companion", ["source", "caution"])
async def test_no_principle_requested_is_unaffected(
    clients, httpx_mock: pytest_httpx.HTTPXMock, companion: str
) -> None:
    """Control: a call that returns no principle does not need its companions."""
    from mcp_zeeker.tools.retrieval import query_table

    _bind(httpx_mock, [c for c in STUB if c != companion])
    httpx_mock.add_callback(_project(STUB), url=_table_url_re())
    envelope = await query_table(database=DB, table=TABLE, columns=["cited_case"])
    assert envelope.data[0]["cited_case"] == STUB["cited_case"]
