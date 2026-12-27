"""Third review: one match at a declared-unique URL, in an answer that says
more rows match.

`fetch` asks for two rows. On a table whose URL is a declared unique key it
may serve the one row stored at exactly the requested URL only when the same
answer does not say further rows match. A row count above one, a continuation
token, the truncation flag or a count that is not a count all say so: the
lookup fails with `upstream_unavailable` (fixed literal, nothing echoed).

A null or absent count is Datasette's own count query timing out and says
nothing: one row, no token, no truncation is a complete answer. Two rows at
exactly the URL keep the ambiguity error whatever else the answer carries.
"""

from __future__ import annotations

import pytest
import pytest_httpx
from fastmcp.exceptions import ToolError

from mcp_zeeker.tools.retrieval import fetch
from tests.tools.test_r2_parent_join import (  # noqa: F401 — fixture re-use
    DB,
    UNAVAILABLE,
    _table_url_re,
    clients,
)

URL = "https://www.elitigation.sg/gd/s/2026_SGHC_1"
AMBIGUOUS = (
    "invalid_query: more than one record has this URL; "
    "read them with query_table using an exact filter on the table's URL column"
)

pytestmark = pytest.mark.usefixtures("clients")


def _row(name: str, url: str = URL) -> dict:
    return {
        "id": name,
        "citation": "[2026] SGHC 1",
        "case_name": name,
        "decision_date": "2026-01-01",
        "source_url": url,
        "summary": "s",
        "created_at": "2026-01-01T00:00:00",
    }


ALPHA = _row("Alpha")
BETA = _row("Beta")
STRAY = _row("Stray", URL.upper())

# One exact match, and the answer says more rows match.
SAYS_MORE = {
    "count_and_token": {"filtered_table_rows_count": 2, "next": "another-page"},
    "count_only": {"filtered_table_rows_count": 2},
    "large_count": {"filtered_table_rows_count": 11108},
    "continuation": {"next": "another-page"},
    "continuation_with_count_one": {"filtered_table_rows_count": 1, "next": "another-page"},
    "truncated": {"truncated": True},
    "truncated_with_count_one": {"filtered_table_rows_count": 1, "truncated": True},
    "count_is_text": {"filtered_table_rows_count": "1"},
    "count_is_negative": {"filtered_table_rows_count": -1},
    "count_is_bool": {"filtered_table_rows_count": True},
    "count_is_float": {"filtered_table_rows_count": 1.0},
}

# One exact match, and nothing in the answer says otherwise.
COMPLETE = {
    "count_one": {"next": None, "truncated": False, "filtered_table_rows_count": 1},
    "count_null": {"next": None, "truncated": False, "filtered_table_rows_count": None},
    "count_absent": {"next": None, "truncated": False},
    "rows_only": {},
    "empty_token": {"next": "", "truncated": False, "filtered_table_rows_count": 1},
}


@pytest.mark.parametrize("fields", SAYS_MORE.values(), ids=SAYS_MORE.keys())
async def test_one_match_in_an_answer_that_says_more_is_not_served(
    httpx_mock: pytest_httpx.HTTPXMock, fields: dict, capsys
) -> None:
    httpx_mock.add_response(url=_table_url_re("judgments"), json={"rows": [ALPHA], **fields})
    with pytest.raises(ToolError) as exc:
        await fetch(database=DB, table="judgments", url=URL)
    assert str(exc.value) == UNAVAILABLE
    out = capsys.readouterr().out
    assert "fetch_inconsistent_answer" in out
    assert URL not in out and "another-page" not in out


@pytest.mark.parametrize("fields", COMPLETE.values(), ids=COMPLETE.keys())
async def test_one_match_in_a_complete_answer_is_served(
    httpx_mock: pytest_httpx.HTTPXMock, fields: dict
) -> None:
    httpx_mock.add_response(url=_table_url_re("judgments"), json={"rows": [ALPHA], **fields})
    envelope = await fetch(database=DB, table="judgments", url=URL)
    assert [r["case_name"] for r in envelope.data] == ["Alpha"]


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"filtered_table_rows_count": 2},
        {"filtered_table_rows_count": 5, "next": "another-page"},
        {"truncated": True},
    ],
    ids=["plain", "count_two", "count_and_token", "truncated"],
)
async def test_two_matches_keep_the_ambiguity_error(
    httpx_mock: pytest_httpx.HTTPXMock, fields: dict
) -> None:
    httpx_mock.add_response(url=_table_url_re("judgments"), json={"rows": [ALPHA, BETA], **fields})
    with pytest.raises(ToolError) as exc:
        await fetch(database=DB, table="judgments", url=URL)
    assert str(exc.value) == AMBIGUOUS


async def test_stray_row_with_a_settled_count_but_truncated_is_not_served(
    httpx_mock: pytest_httpx.HTTPXMock,
) -> None:
    """The stray-row window rule reads the truncation flag too."""
    httpx_mock.add_response(
        url=_table_url_re("judgments"),
        json={
            "rows": [STRAY, ALPHA],
            "next": None,
            "truncated": True,
            "filtered_table_rows_count": 2,
        },
    )
    with pytest.raises(ToolError) as exc:
        await fetch(database=DB, table="judgments", url=URL)
    assert str(exc.value) == UNAVAILABLE


async def test_stray_row_with_a_settled_count_is_still_served(
    httpx_mock: pytest_httpx.HTTPXMock,
) -> None:
    httpx_mock.add_response(
        url=_table_url_re("judgments"),
        json={
            "rows": [STRAY, ALPHA],
            "next": None,
            "truncated": False,
            "filtered_table_rows_count": 2,
        },
    )
    envelope = await fetch(database=DB, table="judgments", url=URL)
    assert [r["case_name"] for r in envelope.data] == ["Alpha"]
