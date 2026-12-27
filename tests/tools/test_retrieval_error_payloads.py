"""SRCH-2 / EVID-1 (review comment 1, same defect class outside search).

An HTTP 200 whose body is not a table answer — an upstream error payload
(`{"ok": false, "error": …}`), or a missing, null or wrong-shaped `rows` — is
an upstream failure, not an empty result:

- `query_table` must not return a successful empty page;
- `fetch` must not report `not_found`;
- the fragment parent join must not report "no such parent" or cache that
  answer as a negative entry.

Each fails with the existing fixed literal `upstream_unavailable: upstream call
failed`. A genuine `{"rows": []}` is still an empty page / `not_found`.
"""

from __future__ import annotations

import re

import httpx
import pytest
import pytest_httpx
from fastmcp.exceptions import ToolError

from mcp_zeeker import config
from mcp_zeeker.core.datasette_client import DatasetteClient
from mcp_zeeker.core.filter_compiler import Filter
from mcp_zeeker.core.metadata_cache import MetadataCache

UNAVAILABLE = "upstream_unavailable: upstream call failed"
DB = "zeeker-judgements"
PARENT_URL = "https://www.elitigation.sg/gd/s/2026_SGHC_1"

# HTTP 200 bodies that are not a table answer.
NOT_AN_ANSWER = {
    "error_payload": {"ok": False, "error": "busy"},
    "error_payload_with_rows": {"ok": False, "error": "busy", "rows": []},
    "error_text_with_rows": {"error": "busy", "rows": []},
    "rows_missing": {"truncated": False, "filtered_table_rows_count": 0},
    "rows_null": {"rows": None},
    "rows_object": {"rows": {}},
    "rows_string": {"rows": "x"},
    "rows_not_objects": {"rows": [1, 2]},
    "json_list": [],
}
EMPTY = {"rows": [], "next": None, "truncated": False, "filtered_table_rows_count": 0}

_COLUMNS = ["id", "citation", "case_name", "decision_date", "source_url", "summary", "created_at"]


def _base() -> str:
    return config.UPSTREAM_URL.rstrip("/")


def _table_url_re(table: str) -> re.Pattern[str]:
    return re.compile(rf"^{re.escape(_base())}/{re.escape(DB)}/{re.escape(table)}\.json(\?.*)?$")


def _db_payload() -> dict:
    return {
        "tables": [
            {
                "name": "judgments",
                "hidden": False,
                "count": 2,
                "columns": _COLUMNS,
                "primary_keys": ["id"],
            },
            {
                "name": "judgments_fragments",
                "hidden": False,
                "count": 5,
                "columns": [
                    "id",
                    "judgment_id",
                    "ordinal",
                    "paragraph_number",
                    "class_name",
                    "section_heading",
                ],
                "primary_keys": ["id"],
            },
        ]
    }


@pytest.fixture
async def clients(httpx_mock: pytest_httpx.HTTPXMock):
    from mcp_zeeker.core.fragment_join import ParentPKCache

    httpx_mock.add_response(
        url=f"{config.UPSTREAM_URL}/-/metadata.json",
        json={"databases": {}},
        is_reusable=True,
        is_optional=True,
    )
    httpx_mock.add_response(url=f"{_base()}/{DB}.json", json=_db_payload(), is_reusable=True)
    httpx_mock.add_response(
        url=f"{_base()}/{DB}/_zeeker_schemas.json",
        json={"columns": ["resource_name", "column_definitions"], "rows": []},
        is_reusable=True,
        is_optional=True,
    )
    async with httpx.AsyncClient(base_url=config.UPSTREAM_URL) as http:
        dc_token = DatasetteClient.bind(DatasetteClient(http))
        mc_token = MetadataCache.bind(MetadataCache(http, config.UPSTREAM_URL, ttl=0))
        # A real TTL, so a wrongly cached negative entry would be served.
        pk_token = ParentPKCache.bind(ParentPKCache(ttl=300))
        try:
            yield
        finally:
            ParentPKCache.reset(pk_token)
            ParentPKCache.clear_singleton()
            MetadataCache.reset(mc_token)
            MetadataCache.clear_singleton()
            DatasetteClient.reset(dc_token)


def _answer(httpx_mock: pytest_httpx.HTTPXMock, table: str, body: object) -> None:
    httpx_mock.add_response(url=_table_url_re(table), json=body, is_reusable=True)


def _table_reads(httpx_mock: pytest_httpx.HTTPXMock, table: str) -> int:
    return sum(1 for r in httpx_mock.get_requests() if r.url.path == f"/{DB}/{table}.json")


@pytest.mark.parametrize("shape", list(NOT_AN_ANSWER))
async def test_query_table_error_body_is_not_an_empty_page(
    clients, httpx_mock: pytest_httpx.HTTPXMock, shape: str
) -> None:
    from mcp_zeeker.tools.retrieval import query_table

    _answer(httpx_mock, "judgments", NOT_AN_ANSWER[shape])
    with pytest.raises(ToolError) as exc:
        await query_table(database=DB, table="judgments")
    assert str(exc.value) == UNAVAILABLE


@pytest.mark.parametrize("shape", list(NOT_AN_ANSWER))
async def test_fetch_error_body_is_not_not_found(
    clients, httpx_mock: pytest_httpx.HTTPXMock, shape: str
) -> None:
    from mcp_zeeker.tools.retrieval import fetch

    _answer(httpx_mock, "judgments", NOT_AN_ANSWER[shape])
    with pytest.raises(ToolError) as exc:
        await fetch(database=DB, table="judgments", url=PARENT_URL)
    assert str(exc.value) == UNAVAILABLE


@pytest.mark.parametrize("shape", list(NOT_AN_ANSWER))
async def test_parent_join_error_body_is_not_a_missing_parent(
    clients, httpx_mock: pytest_httpx.HTTPXMock, shape: str
) -> None:
    """The parent lookup answered with an error body: the join fails, and the
    answer is not cached as "no such parent" — the next call asks again."""
    from mcp_zeeker.tools.retrieval import query_table

    _answer(httpx_mock, "judgments", NOT_AN_ANSWER[shape])
    httpx_mock.add_response(url=_table_url_re("judgments_fragments"), json=EMPTY, is_optional=True)
    filters = [Filter(column="source_url", op="exact", value=PARENT_URL)]
    for _ in range(2):
        with pytest.raises(ToolError) as exc:
            await query_table(database=DB, table="judgments_fragments", filters=filters)
        assert str(exc.value) == UNAVAILABLE
    assert _table_reads(httpx_mock, "judgments") == 2
    assert _table_reads(httpx_mock, "judgments_fragments") == 0


async def test_genuine_empty_answers_are_unchanged(
    clients, httpx_mock: pytest_httpx.HTTPXMock
) -> None:
    """Control: `{"rows": []}` is still an empty page and still `not_found`."""
    from mcp_zeeker.tools.retrieval import fetch, query_table

    _answer(httpx_mock, "judgments", EMPTY)
    envelope = await query_table(database=DB, table="judgments")
    assert envelope.data == []
    with pytest.raises(ToolError) as exc:
        await fetch(database=DB, table="judgments", url=PARENT_URL)
    assert str(exc.value).startswith("not_found:")
