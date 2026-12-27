"""Phase 5 — handler error-path tests for the fragment-join contract.

Plan 05-02 flips all 3 RED stubs to GREEN: keyset cursor malformed (D5-07),
limit cap on fragment-join path (D5-08), fragment-table fall-through (D5-03).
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
from mcp_zeeker.tools.retrieval import query_table
from tests.conftest import _load_fragments_fixture


def _db_url(name: str) -> str:
    base = config.UPSTREAM_URL.rstrip("/")
    return f"{base}/{name}.json"


def _zeeker_schemas_url(db: str) -> str:
    base = config.UPSTREAM_URL.rstrip("/")
    return f"{base}/{db}/_zeeker_schemas.json"


def _metadata_url() -> str:
    return f"{config.UPSTREAM_URL}/-/metadata.json"


def _table_url_re(database: str, table: str) -> re.Pattern[str]:
    base = re.escape(config.UPSTREAM_URL.rstrip("/"))
    return re.compile(rf"^{base}/{re.escape(database)}/{re.escape(table)}\.json(\?.*)?$")


def _empty_schema_payload() -> dict:
    return {
        "columns": [
            "resource_name",
            "schema_version",
            "schema_hash",
            "column_definitions",
            "created_at",
            "updated_at",
        ],
        "rows": [],
    }


def _judgments_db_payload() -> dict:
    return {
        "tables": [
            {
                "name": "judgments",
                "hidden": False,
                "count": 219,
                "columns": [
                    "id",
                    "citation",
                    "case_name",
                    "decision_date",
                    "source_url",
                    "summary",
                    "created_at",
                ],
                "primary_keys": ["id"],
            },
            {
                "name": "judgments_fragments",
                "hidden": False,
                "count": 5000,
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
async def datasette_client(httpx_mock: pytest_httpx.HTTPXMock):
    async with httpx.AsyncClient(base_url=config.UPSTREAM_URL) as http:
        dc = DatasetteClient(http)
        token = DatasetteClient.bind(dc)
        yield dc
        DatasetteClient.reset(token)


@pytest.fixture
async def metadata_cache(httpx_mock: pytest_httpx.HTTPXMock):
    httpx_mock.add_response(
        url=_metadata_url(), json={"databases": {}}, is_reusable=True, is_optional=True
    )
    async with httpx.AsyncClient(base_url=config.UPSTREAM_URL) as http:
        mc = MetadataCache(http, config.UPSTREAM_URL, ttl=0)
        token = MetadataCache.bind(mc)
        yield mc
        MetadataCache.reset(token)
        MetadataCache.clear_singleton()


# ---------------------------------------------------------------------------
# D5-07 — keyset cursor malformed message (fixed literal, no value echo)
# ---------------------------------------------------------------------------


async def test_keyset_cursor_malformed_message(
    bound_parent_pk_cache,
    datasette_client,
    metadata_cache,
    httpx_mock: pytest_httpx.HTTPXMock,
) -> None:
    """D5-07: garbage cursor on fragment-join path raises the EXACT fixed
    literal `invalid_cursor: keyset cursor is malformed`. Cursor contents
    are NEVER echoed in the message (INJ-05)."""
    httpx_mock.add_response(
        url=_db_url("zeeker-judgements"), json=_judgments_db_payload(), is_reusable=True
    )
    httpx_mock.add_response(
        url=_zeeker_schemas_url("zeeker-judgements"),
        json=_empty_schema_payload(),
        is_reusable=True,
    )
    httpx_mock.add_response(
        url=_table_url_re("zeeker-judgements", "judgments"),
        json=_load_fragments_fixture("zeeker_judgements__judgments__parent_lookup.json"),
        is_reusable=True,
    )

    with pytest.raises(ToolError, match=r"^invalid_cursor: keyset cursor is malformed$"):
        await query_table(
            database="zeeker-judgements",
            table="judgments_fragments",
            filters=[
                Filter(
                    column="source_url",
                    op="exact",
                    value="https://www.elitigation.sg/gd/s/2026_SGFC_46",
                )
            ],
            cursor="!!!not-base64!!!",
        )


# ---------------------------------------------------------------------------
# D5-08 — limit cap on fragment-join path
# ---------------------------------------------------------------------------


async def test_limit_cap_on_fragment_join(
    bound_parent_pk_cache,
    datasette_client,
    metadata_cache,
    httpx_mock: pytest_httpx.HTTPXMock,
) -> None:
    """D5-08: limit=101 on fragment-join path raises the EXACT fixed literal
    `invalid_filter_op: limit exceeds fragment-join cap of 100`. No `{limit}`
    interpolation in the message (INJ-05)."""
    httpx_mock.add_response(
        url=_db_url("zeeker-judgements"), json=_judgments_db_payload(), is_reusable=True
    )
    httpx_mock.add_response(
        url=_zeeker_schemas_url("zeeker-judgements"),
        json=_empty_schema_payload(),
        is_reusable=True,
    )
    httpx_mock.add_response(
        url=_table_url_re("zeeker-judgements", "judgments"),
        json=_load_fragments_fixture("zeeker_judgements__judgments__parent_lookup.json"),
        is_reusable=True,
    )

    with pytest.raises(
        ToolError,
        match=r"^invalid_filter_op: limit exceeds fragment-join cap of 100$",
    ):
        await query_table(
            database="zeeker-judgements",
            table="judgments_fragments",
            filters=[
                Filter(
                    column="source_url",
                    op="exact",
                    value="https://www.elitigation.sg/gd/s/2026_SGFC_46",
                )
            ],
            limit=101,
        )


# ---------------------------------------------------------------------------
# D5-03 — fragment-table fall-through (no eq-URL filter)
# ---------------------------------------------------------------------------


async def test_fragment_table_without_eq_filter_is_rejected_as_uncitable(
    bound_parent_pk_cache,
    datasette_client,
    metadata_cache,
    httpx_mock: pytest_httpx.HTTPXMock,
) -> None:
    """EVID-1 (supersedes the D5-03 fall-through): a fragment-table query
    WITHOUT an exact parent-URL filter could only return passages with no
    citable source (fragments carry no URL; the parent key is withheld), so it
    fails explicitly with a fixed invalid_query literal BEFORE any parent
    lookup or fragment-table request. Before EVID-1 this returned arbitrary
    fragments each cited by a bare retrieval timestamp."""
    from mcp_zeeker.core.visibility import UNCITABLE_FRAGMENT_QUERY_MESSAGE

    httpx_mock.add_response(
        url=_db_url("zeeker-judgements"), json=_judgments_db_payload(), is_reusable=True
    )
    httpx_mock.add_response(
        url=_zeeker_schemas_url("zeeker-judgements"),
        json=_empty_schema_payload(),
        is_reusable=True,
    )

    with pytest.raises(ToolError) as exc_info:
        await query_table(
            database="zeeker-judgements",
            table="judgments_fragments",
            filters=[Filter(column="ordinal", op="gt", value=5)],
        )
    assert str(exc_info.value) == UNCITABLE_FRAGMENT_QUERY_MESSAGE

    # Neither the parent table nor the fragment table was read.
    paths = {r.url.path for r in httpx_mock.get_requests()}
    assert "/zeeker-judgements/judgments.json" not in paths
    assert "/zeeker-judgements/judgments_fragments.json" not in paths
