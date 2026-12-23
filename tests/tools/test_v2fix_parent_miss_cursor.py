"""R01 sibling (verifier V1): a parent miss still validates the cursor.

Invariant: a `query_table` call on a fragment table whose parent URL matched no
parent returns an empty page WITHOUT reading the fragment table (R01) — and is
otherwise validated like any other call: a cursor that does not decode for the
request is `invalid_cursor`, as at 3171d2f and at the PR before the R01 fix.
The R01 fix moved the empty-page return ahead of the cursor decode, so a
garbage cursor (or a continuation cursor whose parent has since disappeared)
got a successful empty page instead of the fixed `invalid_cursor` literal.
"""

from __future__ import annotations

import pytest
import pytest_httpx
from fastmcp.exceptions import ToolError

from tests.tools.test_r2_parent_join import (  # noqa: F401 — fixture re-use
    DB,
    EMPTY,
    _filters,
    _reads,
    _table_url_re,
    clients,
)


@pytest.mark.usefixtures("clients")
@pytest.mark.parametrize("cursor", ["not-a-cursor", "eyJ2IjoxfQ", ""])
async def test_parent_miss_with_an_undecodable_cursor_is_invalid_cursor(
    httpx_mock: pytest_httpx.HTTPXMock, cursor: str
) -> None:
    from mcp_zeeker.tools.retrieval import query_table

    httpx_mock.add_response(url=_table_url_re("judgments"), json=EMPTY)
    with pytest.raises(ToolError) as exc:
        await query_table(
            database=DB, table="judgments_fragments", filters=_filters(), cursor=cursor
        )
    assert str(exc.value).startswith("invalid_cursor: ")
    assert _reads(httpx_mock, "judgments_fragments") == 0


@pytest.mark.usefixtures("clients")
async def test_parent_miss_without_a_cursor_is_an_empty_page(
    httpx_mock: pytest_httpx.HTTPXMock,
) -> None:
    """Control (R01): the miss itself is an empty page and no fragment read."""
    from mcp_zeeker.tools.retrieval import query_table

    httpx_mock.add_response(url=_table_url_re("judgments"), json=EMPTY)
    envelope = await query_table(database=DB, table="judgments_fragments", filters=_filters())
    assert envelope.data == []
    assert _reads(httpx_mock, "judgments_fragments") == 0
