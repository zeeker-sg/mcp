"""Why the prompts never identify a record by `source_url` alone (review 16).

Neither suggested table declares `source_url` unique. Two case summaries can share one URL;
`fetch` silently returns only the first, while an exact-filter `query_table` returns both so the
caller can compare `headline` / `citation` before relying on a row.
"""

from __future__ import annotations

import re

import httpx
import pytest
import pytest_httpx

from mcp_zeeker import config
from mcp_zeeker.core.datasette_client import DatasetteClient
from mcp_zeeker.core.metadata_cache import MetadataCache
from mcp_zeeker.tools.retrieval import fetch, query_table

SHARED_URL = "https://www.elitigation.sg/gd/s/2026_SGHC_7"
COLUMNS = ["headline", "summary", "date", "source_url"]


def _rows() -> list[dict]:
    return [
        {
            "headline": "Summary of the first holding",
            "summary": "s1",
            "date": "2026-01-02",
            "source_url": SHARED_URL,
        },
        {
            "headline": "Summary of an unrelated holding",
            "summary": "s2",
            "date": "2026-01-03",
            "source_url": SHARED_URL,
        },
    ]


def _table_re() -> re.Pattern[str]:
    base = re.escape(config.UPSTREAM_URL.rstrip("/"))
    return re.compile(rf"^{base}/sg-law-cookies/cookies\.json(\?.*)?$")


@pytest.fixture
async def env(httpx_mock: pytest_httpx.HTTPXMock):
    base = config.UPSTREAM_URL.rstrip("/")
    httpx_mock.add_response(
        url=f"{base}/sg-law-cookies.json",
        json={
            "tables": [
                {
                    "name": "cookies",
                    "hidden": False,
                    "count": 2,
                    "columns": COLUMNS,
                    "primary_keys": [],
                }
            ]
        },
        is_reusable=True,
    )
    httpx_mock.add_response(
        url=f"{base}/sg-law-cookies/_zeeker_schemas.json",
        json={"columns": ["resource_name", "column_definitions"], "rows": []},
        is_reusable=True,
        is_optional=True,
    )
    httpx_mock.add_response(
        url=_table_re(),
        json={
            "rows": _rows(),
            "columns": COLUMNS,
            "next": None,
            "truncated": False,
            "filtered_table_rows_count": 2,
        },
        is_reusable=True,
    )
    httpx_mock.add_response(
        url=f"{config.UPSTREAM_URL}/-/metadata.json",
        json={"databases": {}},
        is_reusable=True,
        is_optional=True,
    )
    async with httpx.AsyncClient(base_url=config.UPSTREAM_URL) as http:
        mc_token = MetadataCache.bind(MetadataCache(http, config.UPSTREAM_URL, ttl=0))
        dc_token = DatasetteClient.bind(DatasetteClient(http))
        yield
        DatasetteClient.reset(dc_token)
        MetadataCache.reset(mc_token)
        MetadataCache.clear_singleton()


async def test_exact_source_url_filter_returns_both_rows_but_fetch_returns_one(env):
    envelope = await query_table(
        "sg-law-cookies",
        "cookies",
        filters=[{"column": "source_url", "op": "exact", "value": SHARED_URL}],
    )
    assert [r["headline"] for r in envelope.data] == [
        "Summary of the first holding",
        "Summary of an unrelated holding",
    ]

    fetched = await fetch("sg-law-cookies", "cookies", url=SHARED_URL)
    assert len(fetched.data) == 1, "fetch returns only the first of several matches"
    assert fetched.data[0]["headline"] == "Summary of the first holding"
