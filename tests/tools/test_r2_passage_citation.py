"""R01 (second review, passage half): a passage citation never carries a
value that came from the caller.

Invariant: a fragment row's `_citation` is built only from the parent's
stored locator, read from a validated parent row; the caller's filter value
never appears in a citation or anywhere else in a response. A parent row that
cannot prove it is the requested parent (NULL or different URL, missing or
bad ID) fails the call with `upstream_unavailable` and caches nothing, cold
or warm.
"""

from __future__ import annotations

import json

import pytest
import pytest_httpx
from fastmcp.exceptions import ToolError

from mcp_zeeker.core.filter_compiler import Filter
from tests.tools.test_r2_parent_join import (  # noqa: F401 — fixture re-use
    DB,
    EMPTY,
    MALFORMED_PARENTS,
    UNAVAILABLE,
    _fragments,
    _parent,
    _reads,
    _table_url_re,
    clients,
)

STORED = "https://www.elitigation.sg/gd/s/2026_SGHC_1"
# A caller value that normalizes to STORED but is spelled differently, so it
# is detectable if it ever leaks into a response.
SENTINEL_VARIANT = "http://WWW.ELITIGATION.SG/gd/s/2026_SGHC_1/"
# A caller value that is not the stored parent at all.
SENTINEL_OTHER = "https://sentinel.example.test/requested"


def _dump(envelope) -> str:
    return json.dumps(envelope.model_dump(mode="json"))


def _filters(url: str) -> list[Filter]:
    return [Filter(column="source_url", op="exact", value=url)]


@pytest.mark.parametrize("shape", list(MALFORMED_PARENTS))
async def test_sentinel_parent_url_never_cited(
    clients, httpx_mock: pytest_httpx.HTTPXMock, shape: str
) -> None:
    """Invariant (R01): the parent row does not prove it is the parent the
    caller named, so no passage is cited — never with the caller's URL."""
    from mcp_zeeker.tools.retrieval import query_table

    row = dict(MALFORMED_PARENTS[shape])
    httpx_mock.add_response(url=_table_url_re("judgments"), json=_parent(**row), is_reusable=True)
    httpx_mock.add_response(
        url=_table_url_re("judgments_fragments"), json=_fragments(), is_optional=True
    )
    for _ in range(2):  # cold, then (if anything were cached) warm
        with pytest.raises(ToolError) as exc:
            await query_table(
                database=DB, table="judgments_fragments", filters=_filters(SENTINEL_OTHER)
            )
        assert str(exc.value) == UNAVAILABLE
        assert SENTINEL_OTHER not in str(exc.value)
    assert _reads(httpx_mock, "judgments") == 2
    assert _reads(httpx_mock, "judgments_fragments") == 0


async def test_null_parent_url_does_not_cite_the_callers_filter(
    clients, httpx_mock: pytest_httpx.HTTPXMock
) -> None:
    """The reviewer's case: a parent with an ID and a NULL URL used to cite
    `<caller's URL> at [7]`. It now fails, then succeeds once upstream is
    corrected, citing the stored URL."""
    from mcp_zeeker.tools.retrieval import query_table

    httpx_mock.add_response(
        url=_table_url_re("judgments"),
        json=_parent(id="2026_SGHC_1", source_url=None, created_at="x"),
    )
    httpx_mock.add_response(
        url=_table_url_re("judgments"),
        json=_parent(id="2026_SGHC_1", source_url=STORED, created_at="x"),
    )
    httpx_mock.add_response(url=_table_url_re("judgments_fragments"), json=_fragments())
    with pytest.raises(ToolError) as exc:
        await query_table(database=DB, table="judgments_fragments", filters=_filters(STORED))
    assert str(exc.value) == UNAVAILABLE
    envelope = await query_table(database=DB, table="judgments_fragments", filters=_filters(STORED))
    assert [r["_citation"] for r in envelope.data] == [f"{STORED} at [7]"]


async def test_variant_spelling_is_cited_as_stored_cold(
    clients, httpx_mock: pytest_httpx.HTTPXMock
) -> None:
    """Cold cache: the caller spells the parent URL differently; the citation
    carries the URL the parent table stores, never the caller's spelling."""
    from mcp_zeeker.tools.retrieval import query_table

    httpx_mock.add_response(
        url=_table_url_re("judgments"),
        json=_parent(id="2026_SGHC_1", source_url=STORED, created_at="x"),
    )
    httpx_mock.add_response(url=_table_url_re("judgments_fragments"), json=_fragments())
    envelope = await query_table(
        database=DB, table="judgments_fragments", filters=_filters(SENTINEL_VARIANT)
    )
    assert [r["_citation"] for r in envelope.data] == [f"{STORED} at [7]"]
    assert SENTINEL_VARIANT not in _dump(envelope)


async def test_variant_spelling_is_cited_as_stored_warm(
    clients, httpx_mock: pytest_httpx.HTTPXMock
) -> None:
    """Warm cache: a validated parent read once serves a later variant call,
    still citing the stored URL."""
    from mcp_zeeker.tools.retrieval import query_table

    httpx_mock.add_response(
        url=_table_url_re("judgments"),
        json=_parent(id="2026_SGHC_1", source_url=STORED, created_at="x"),
    )
    httpx_mock.add_response(
        url=_table_url_re("judgments_fragments"), json=_fragments(), is_reusable=True
    )
    await query_table(database=DB, table="judgments_fragments", filters=_filters(STORED))
    envelope = await query_table(
        database=DB, table="judgments_fragments", filters=_filters(SENTINEL_VARIANT)
    )
    assert [r["_citation"] for r in envelope.data] == [f"{STORED} at [7]"]
    assert SENTINEL_VARIANT not in _dump(envelope)
    assert _reads(httpx_mock, "judgments") == 1


async def test_unmatched_parent_is_an_empty_page(
    clients, httpx_mock: pytest_httpx.HTTPXMock
) -> None:
    """Control: a genuine empty parent answer is an empty page, no fragment read."""
    from mcp_zeeker.tools.retrieval import query_table

    httpx_mock.add_response(url=_table_url_re("judgments"), json=EMPTY)
    envelope = await query_table(
        database=DB, table="judgments_fragments", filters=_filters(SENTINEL_OTHER)
    )
    assert envelope.data == []
    assert SENTINEL_OTHER not in _dump(envelope)
    assert _reads(httpx_mock, "judgments_fragments") == 0
