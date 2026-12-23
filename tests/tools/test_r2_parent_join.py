"""R01 (second review): validate the parent row before caching a passage join.

Invariant: the fragment parent join caches a parent (positively) only when
the parent row upstream returned has a usable stored ID (a non-blank string
or an integer) and a stored locator that passes `locator_url_usable` and is
the parent that was requested (it normalizes to the requested URL). A
malformed or mismatched row fails the call with `upstream_unavailable` and
writes nothing to either cache; a negative entry is written only for a
genuine empty answer, so a corrected upstream is read again on the next call.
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
OTHER_URL = "https://www.elitigation.sg/gd/s/2026_SGHC_2"
EMPTY = {"rows": [], "next": None, "truncated": False, "filtered_table_rows_count": 0}

_COLUMNS = ["id", "citation", "case_name", "decision_date", "source_url", "summary", "created_at"]
_FRAGMENT_COLUMNS = [
    "id",
    "judgment_id",
    "ordinal",
    "paragraph_number",
    "class_name",
    "section_heading",
]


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
                "columns": _FRAGMENT_COLUMNS,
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
        # A real TTL, so a wrongly cached entry would be served.
        pk_token = ParentPKCache.bind(ParentPKCache(ttl=300))
        try:
            yield
        finally:
            ParentPKCache.reset(pk_token)
            ParentPKCache.clear_singleton()
            MetadataCache.reset(mc_token)
            MetadataCache.clear_singleton()
            DatasetteClient.reset(dc_token)


def _parent(**row: object) -> dict:
    return {"rows": [row], "next": None, "truncated": False, "filtered_table_rows_count": 1}


def _good_parent(url: str = PARENT_URL) -> dict:
    return _parent(id="2026_SGHC_1", source_url=url, created_at="2026-01-01T00:00:00")


def _fragments() -> dict:
    return {
        "rows": [
            {
                "id": "2026_SGHC_1_0001",
                "judgment_id": "2026_SGHC_1",
                "ordinal": 1,
                "paragraph_number": "7",
                "class_name": "Judg-1",
                "section_heading": "Facts",
            }
        ],
        "next": None,
        "truncated": False,
        "filtered_table_rows_count": None,
    }


def _reads(httpx_mock: pytest_httpx.HTTPXMock, table: str) -> int:
    return sum(1 for r in httpx_mock.get_requests() if r.url.path == f"/{DB}/{table}.json")


def _filters(url: str = PARENT_URL) -> list[Filter]:
    return [Filter(column="source_url", op="exact", value=url)]


# A parent row the join must not trust: it cannot prove it is the parent that
# was requested, or it has no usable ID.
MALFORMED_PARENTS = {
    "null_url": {"id": "2026_SGHC_1", "source_url": None, "created_at": "x"},
    "url_column_absent": {"id": "2026_SGHC_1", "created_at": "x"},
    "blank_url": {"id": "2026_SGHC_1", "source_url": "  ", "created_at": "x"},
    "placeholder_url": {"id": "2026_SGHC_1", "source_url": "unavailable", "created_at": "x"},
    "malformed_port_url": {
        "id": "2026_SGHC_1",
        "source_url": "https://www.elitigation.sg:99999/gd/s/2026_SGHC_1",
        "created_at": "x",
    },
    "different_valid_url": {"id": "2026_SGHC_2", "source_url": OTHER_URL, "created_at": "x"},
    "url_non_string": {"id": "2026_SGHC_1", "source_url": 7, "created_at": "x"},
    "id_missing": {"source_url": PARENT_URL, "created_at": "x"},
    "id_null": {"id": None, "source_url": PARENT_URL, "created_at": "x"},
    "id_blank": {"id": "  ", "source_url": PARENT_URL, "created_at": "x"},
    "id_bool": {"id": True, "source_url": PARENT_URL, "created_at": "x"},
    "id_list": {"id": ["2026_SGHC_1"], "source_url": PARENT_URL, "created_at": "x"},
    "id_object": {"id": {"v": "2026_SGHC_1"}, "source_url": PARENT_URL, "created_at": "x"},
    "id_float": {"id": 1.5, "source_url": PARENT_URL, "created_at": "x"},
}


@pytest.mark.parametrize("shape", list(MALFORMED_PARENTS))
async def test_malformed_parent_fails_and_is_not_cached(
    clients, httpx_mock: pytest_httpx.HTTPXMock, shape: str
) -> None:
    """Invariant (R01): a malformed or mismatched parent row is
    `upstream_unavailable` and caches nothing — neither a positive nor a
    negative entry. Malformed first read, corrected upstream on the second
    call: the second call reads the parent again and succeeds."""
    from mcp_zeeker.tools.retrieval import query_table

    httpx_mock.add_response(
        url=_table_url_re("judgments"), json=_parent(**MALFORMED_PARENTS[shape])
    )
    httpx_mock.add_response(url=_table_url_re("judgments"), json=_good_parent())
    httpx_mock.add_response(url=_table_url_re("judgments_fragments"), json=_fragments())

    with pytest.raises(ToolError) as exc:
        await query_table(database=DB, table="judgments_fragments", filters=_filters())
    assert str(exc.value) == UNAVAILABLE
    assert _reads(httpx_mock, "judgments_fragments") == 0

    envelope = await query_table(database=DB, table="judgments_fragments", filters=_filters())
    assert len(envelope.data) == 1
    assert _reads(httpx_mock, "judgments") == 2
    assert _reads(httpx_mock, "judgments_fragments") == 1


@pytest.mark.parametrize("shape", ["different_valid_url", "id_missing", "null_url"])
async def test_malformed_parent_fails_every_time_while_upstream_stays_wrong(
    clients, httpx_mock: pytest_httpx.HTTPXMock, shape: str
) -> None:
    """Invariant (R01): nothing is cached from a bad parent row, so a repeat
    call is not served a cached wrong answer — it reads again and fails again."""
    from mcp_zeeker.tools.retrieval import query_table

    httpx_mock.add_response(
        url=_table_url_re("judgments"), json=_parent(**MALFORMED_PARENTS[shape]), is_reusable=True
    )
    for _ in range(2):
        with pytest.raises(ToolError) as exc:
            await query_table(database=DB, table="judgments_fragments", filters=_filters())
        assert str(exc.value) == UNAVAILABLE
    assert _reads(httpx_mock, "judgments") == 2
    assert _reads(httpx_mock, "judgments_fragments") == 0


async def test_integer_parent_id_is_usable(clients, httpx_mock: pytest_httpx.HTTPXMock) -> None:
    """Control: an integer primary key is a usable stored ID."""
    from mcp_zeeker.tools.retrieval import query_table

    httpx_mock.add_response(
        url=_table_url_re("judgments"),
        json=_parent(id=41, source_url=PARENT_URL, created_at="x"),
    )
    httpx_mock.add_response(url=_table_url_re("judgments_fragments"), json=_fragments())
    envelope = await query_table(database=DB, table="judgments_fragments", filters=_filters())
    assert len(envelope.data) == 1
    fragment_request = next(
        r for r in httpx_mock.get_requests() if r.url.path.endswith("/judgments_fragments.json")
    )
    assert fragment_request.url.params.get("judgment_id__exact") == "41"


async def test_valid_parent_is_cached_warm(clients, httpx_mock: pytest_httpx.HTTPXMock) -> None:
    """Control (warm cache): a valid parent is read once; a later call, also
    with a variant spelling of the same URL, re-uses it."""
    from mcp_zeeker.tools.retrieval import query_table

    httpx_mock.add_response(url=_table_url_re("judgments"), json=_good_parent())
    httpx_mock.add_response(
        url=_table_url_re("judgments_fragments"), json=_fragments(), is_reusable=True
    )
    for url in (PARENT_URL, PARENT_URL + "/", PARENT_URL.replace("https://", "http://")):
        envelope = await query_table(
            database=DB, table="judgments_fragments", filters=_filters(url)
        )
        assert len(envelope.data) == 1
    assert _reads(httpx_mock, "judgments") == 1


async def test_genuine_empty_parent_answer_is_negatively_cached(
    clients, httpx_mock: pytest_httpx.HTTPXMock
) -> None:
    """Control: a valid empty answer is an empty page and is cached."""
    from mcp_zeeker.tools.retrieval import query_table

    httpx_mock.add_response(url=_table_url_re("judgments"), json=EMPTY)
    for _ in range(2):
        envelope = await query_table(database=DB, table="judgments_fragments", filters=_filters())
        assert envelope.data == []
    assert _reads(httpx_mock, "judgments") == 1
    assert _reads(httpx_mock, "judgments_fragments") == 0


async def test_variant_miss_does_not_hide_the_stored_parent(
    clients, httpx_mock: pytest_httpx.HTTPXMock
) -> None:
    """Invariant (R01, negative cache): a negative entry answers only the
    exact string that was looked up. The upstream lookup is exact, so a
    variant spelling that matched nothing must not hide the parent from a
    later call with the URL as stored."""
    from mcp_zeeker.tools.retrieval import query_table

    stored = PARENT_URL
    variant = PARENT_URL.replace("https://", "http://")
    httpx_mock.add_response(url=_table_url_re("judgments"), json=EMPTY)
    httpx_mock.add_response(url=_table_url_re("judgments"), json=_good_parent(stored))
    httpx_mock.add_response(url=_table_url_re("judgments_fragments"), json=_fragments())

    assert (
        await query_table(database=DB, table="judgments_fragments", filters=_filters(variant))
    ).data == []
    envelope = await query_table(database=DB, table="judgments_fragments", filters=_filters(stored))
    assert len(envelope.data) == 1
    assert _reads(httpx_mock, "judgments") == 2
