"""SRCH-2 totality: an upstream answer that is valid JSON of the wrong shape
fails its own target (`upstream_error`); it never aborts the whole search.

Malformed (non-JSON) answers were already covered; a JSON object whose
`rows` is not a list of objects escaped the per-target worker as an
AttributeError / TypeError and surfaced as an uncatalogued
"unhandled errors in a TaskGroup" error.
"""

from __future__ import annotations

import httpx
import pytest

from mcp_zeeker import config
from tests.perf.catalog_upstream import UPSTREAM_ERROR_MARKER, CatalogUpstream, catalog_env

SHAPES = {
    "rows_string": {"rows": UPSTREAM_ERROR_MARKER, "filtered_table_rows_count": 1},
    "rows_object": {"rows": {"a": UPSTREAM_ERROR_MARKER}, "filtered_table_rows_count": 1},
    "rows_of_lists": {"rows": [[UPSTREAM_ERROR_MARKER]], "filtered_table_rows_count": 1},
    "rows_of_strings": {"rows": [UPSTREAM_ERROR_MARKER], "filtered_table_rows_count": 1},
}


class _Shaped(CatalogUpstream):
    def __init__(self, body: dict, channel: str) -> None:
        super().__init__()
        self.body = body
        self.channel = channel

    def _respond(self, seen, request):
        if seen.target == ("zeeker-judgements", "judgments", self.channel):
            return httpx.Response(200, json=self.body)
        return super()._respond(seen, request)


@pytest.mark.parametrize("ranking", ["legacy", "bm25_rrf"])
@pytest.mark.parametrize("channel", ["record", "passage"])
@pytest.mark.parametrize("shape", list(SHAPES))
async def test_wrong_shaped_rows_fail_only_their_target(monkeypatch, ranking, channel, shape):
    if ranking == "legacy" and channel == "passage":
        pytest.skip("no passage channel in the legacy ranking mode")
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    async with catalog_env(_Shaped(SHAPES[shape], channel)) as env:
        result = await env.client.call_tool(
            "search", {"query": "retention", "include_coverage": True}, raise_on_error=False
        )
    text = result.content[0].text
    assert not result.is_error, text[:200]
    assert UPSTREAM_ERROR_MARKER not in text
    coverage = result.structured_content["pagination"]["coverage"]
    entry = next(
        t
        for t in coverage["targets"]
        if t["table"] == "judgments" and t["channel"] == channel and t["collection"] == "judgments"
    )
    assert entry["status"] == "failed" and entry["reason"] == "upstream_error"
    assert coverage["query_status"] == "partial"
    assert result.structured_content["pagination"]["failed_tables"] == 1
