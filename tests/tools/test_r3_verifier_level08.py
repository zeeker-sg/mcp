"""Third review, findings of the independent verifier (`fetch` uniqueness).

Pins for behaviour that was right but that no test held in place:

- the stray-row window is settled only by a count EQUAL to the rows returned
  (a count below them does not settle it);
- the one-match rule applies only where the URL is a declared unique key: any
  other URL-keyed table keeps the legacy first-row answer, while its miss path
  still refuses an empty answer that contradicts itself.
"""

from __future__ import annotations

import re

import httpx
import pytest
from fastmcp.exceptions import ToolError

from mcp_zeeker import config
from mcp_zeeker.core.datasette_client import DatasetteClient
from mcp_zeeker.core.metadata_cache import MetadataCache
from mcp_zeeker.tools.retrieval import fetch
from tests.tools.test_r2_parent_join import (  # noqa: F401 — fixture re-use
    DB,
    PARENT_URL,
    UNAVAILABLE,
    _table_url_re,
    clients,
)


def _judgment(name: str, url: str) -> dict:
    return {
        "id": name,
        "citation": "[2026] SGHC 1",
        "case_name": name,
        "decision_date": "2026-01-01",
        "source_url": url,
        "summary": "s",
        "created_at": "2026-01-01T00:00:00",
    }


@pytest.mark.usefixtures("clients")
@pytest.mark.parametrize("count", [1, 0])
async def test_stray_row_with_a_count_below_the_rows_returned_is_not_served(
    httpx_mock, count
) -> None:
    httpx_mock.add_response(
        url=_table_url_re("judgments"),
        json={
            "rows": [_judgment("Stray", PARENT_URL.upper()), _judgment("Alpha", PARENT_URL)],
            "next": None,
            "truncated": False,
            "filtered_table_rows_count": count,
        },
    )
    with pytest.raises(ToolError) as exc:
        await fetch(database=DB, table="judgments", url=PARENT_URL)
    assert str(exc.value) == UNAVAILABLE


# A URL-keyed table whose URL is NOT a declared unique key.
SLW = "sglawwatch"
LINK = "https://www.singaporelawwatch.sg/Results/vr3"
_SLW_COLUMNS = [
    "id",
    "title",
    "author",
    "pub_date",
    "link",
    "content_type",
    "description",
    "full_text",
    "imported_on",
]


@pytest.fixture
async def slw(httpx_mock):
    base = config.UPSTREAM_URL.rstrip("/")
    httpx_mock.add_response(
        url=f"{config.UPSTREAM_URL}/-/metadata.json",
        json={"databases": {}},
        is_reusable=True,
        is_optional=True,
    )
    httpx_mock.add_response(
        url=f"{base}/{SLW}.json",
        json={
            "tables": [
                {
                    "name": "commentaries",
                    "hidden": False,
                    "count": 2,
                    "columns": _SLW_COLUMNS,
                    "primary_keys": ["id"],
                }
            ]
        },
        is_reusable=True,
    )
    httpx_mock.add_response(
        url=f"{base}/{SLW}/_zeeker_schemas.json",
        json={"columns": ["resource_name", "column_definitions"], "rows": []},
        is_reusable=True,
        is_optional=True,
    )
    async with httpx.AsyncClient(base_url=config.UPSTREAM_URL) as http:
        dc = DatasetteClient.bind(DatasetteClient(http))
        mc = MetadataCache.bind(MetadataCache(http, config.UPSTREAM_URL, ttl=0))
        try:
            yield re.compile(rf"^{re.escape(base)}/{SLW}/commentaries\.json(\?.*)?$")
        finally:
            MetadataCache.reset(mc)
            MetadataCache.clear_singleton()
            DatasetteClient.reset(dc)


def _commentary() -> dict:
    return {
        "id": 1,
        "title": "Alpha",
        "author": "A",
        "pub_date": "2026-01-01",
        "link": LINK,
        "content_type": "article",
        "description": "d",
        "imported_on": "2026-01-01",
    }


def test_the_control_table_is_not_a_declared_unique_key() -> None:
    decl = next(t for t in config.CATALOG.tables if t.key == f"{SLW}.commentaries")
    assert decl.url_column == "link" and not decl.unique_url


@pytest.mark.parametrize(
    "fields",
    [{"filtered_table_rows_count": 2}, {"next": "another-page"}, {"truncated": True}],
    ids=["count", "token", "truncated"],
)
async def test_a_table_without_a_unique_url_keeps_the_first_row_answer(
    httpx_mock, slw, fields
) -> None:
    httpx_mock.add_response(url=slw, json={"rows": [_commentary()], **fields})
    envelope = await fetch(database=SLW, table="commentaries", url=LINK)
    assert [r["title"] for r in envelope.data] == ["Alpha"]


async def test_a_table_without_a_unique_url_still_refuses_a_contradicted_miss(
    httpx_mock, slw
) -> None:
    httpx_mock.add_response(url=slw, json={"rows": [], "filtered_table_rows_count": 1})
    with pytest.raises(ToolError) as exc:
        await fetch(database=SLW, table="commentaries", url=LINK)
    assert str(exc.value) == UNAVAILABLE
