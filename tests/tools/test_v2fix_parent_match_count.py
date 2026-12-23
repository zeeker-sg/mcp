"""R01 sibling (verifier V1): the parent answer's match count is part of the
answer the join validates.

Invariant: the fragment parent join writes a cache entry only from a parent
answer that is well formed in every part it reads. The parent row was already
validated (R01); its `filtered_table_rows_count` is read too (FRAG-06
multi-match warning), and before this fix it was parsed with `int()` AFTER both
caches were written. A count `int()` cannot parse (`"abc"`, a list, an object)
raised a raw ValueError/TypeError — not `upstream_unavailable` (the error
middleware masks an unexpected exception as `Tool call failed`) — and the
parent it came with stayed cached, so the next call was served from that
answer. A numeric string, a fraction, a boolean or a negative count was
silently coerced by `int()` and accepted. Now every count that is not a
non-negative integer or null is `upstream_unavailable` and nothing is cached:
a corrected upstream is read on the next call. A null count (Datasette's own
count timed out) is still read as one match.
"""

from __future__ import annotations

import pytest
import pytest_httpx
from fastmcp.exceptions import ToolError

from tests.tools.test_r2_parent_join import (  # noqa: F401 — fixture re-use
    DB,
    UNAVAILABLE,
    _filters,
    _fragments,
    _good_parent,
    _reads,
    _table_url_re,
    clients,
)

BAD_COUNTS = {
    "text": "abc",
    "numeric_text": "2",
    "list": [2],
    "object": {"n": 2},
    "fraction": 2.5,
    "bool": True,
    "negative": -3,
}


@pytest.mark.usefixtures("clients")
@pytest.mark.parametrize("shape", list(BAD_COUNTS))
async def test_malformed_match_count_fails_and_caches_nothing(
    httpx_mock: pytest_httpx.HTTPXMock, shape: str
) -> None:
    """Malformed count on the first read, corrected upstream on the second:
    the first call is `upstream_unavailable` before any fragment read, and the
    second reads the parent again instead of re-using the first answer."""
    from mcp_zeeker.tools.retrieval import query_table

    bad = _good_parent()
    bad["filtered_table_rows_count"] = BAD_COUNTS[shape]
    httpx_mock.add_response(url=_table_url_re("judgments"), json=bad)
    httpx_mock.add_response(url=_table_url_re("judgments"), json=_good_parent())
    httpx_mock.add_response(url=_table_url_re("judgments_fragments"), json=_fragments())

    with pytest.raises(ToolError) as exc:
        await query_table(database=DB, table="judgments_fragments", filters=_filters())
    assert str(exc.value) == UNAVAILABLE
    assert _reads(httpx_mock, "judgments_fragments") == 0

    envelope = await query_table(database=DB, table="judgments_fragments", filters=_filters())
    assert len(envelope.data) == 1
    assert _reads(httpx_mock, "judgments") == 2


@pytest.mark.usefixtures("clients")
@pytest.mark.parametrize("count", [None, 0, 1, 3])
async def test_integer_or_null_match_count_is_accepted(
    httpx_mock: pytest_httpx.HTTPXMock, count: object
) -> None:
    """Control: an integer count (a multi-match logs a warning) or a null one
    is a well-formed answer; the parent is used and cached."""
    from mcp_zeeker.tools.retrieval import query_table

    good = _good_parent()
    good["filtered_table_rows_count"] = count
    httpx_mock.add_response(url=_table_url_re("judgments"), json=good)
    httpx_mock.add_response(
        url=_table_url_re("judgments_fragments"), json=_fragments(), is_reusable=True
    )
    for _ in range(2):
        envelope = await query_table(database=DB, table="judgments_fragments", filters=_filters())
        assert len(envelope.data) == 1
    assert _reads(httpx_mock, "judgments") == 1
