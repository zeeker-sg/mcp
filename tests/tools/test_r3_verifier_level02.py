"""Third review, findings of the independent verifier (this branch's share).

1. `query_table`, first page. With no cursor sent, no continuation token and
   no truncation, the rows returned ARE the whole answer, and the caller is
   told so (`next_cursor: null`, `truncated: false`). A row count above the
   rows returned contradicts that: the page is an upstream failure, not a
   complete answer. This is the route `fetch`'s ambiguity error sends a caller
   to. A continuation page is different and unchanged: there the count is the
   whole filtered set, so zero rows with a positive count is an ordinary last
   page. A token or the truncation flag is passed to the caller as before.
2. `next_url` without `next` also says "there is another page".
3. Pins for behaviour that was right but untested: a falsy truncation flag
   that is not `false`, and a parent-miss log line that binds names only
   whichever field contradicts.
"""

from __future__ import annotations

import pytest
from fastmcp.exceptions import ToolError

from mcp_zeeker.core import upstream_answer
from mcp_zeeker.core.filter_compiler import Filter
from mcp_zeeker.tools.retrieval import fetch, query_table
from tests.tools.test_r2_parent_join import (
    DB,
    EMPTY,
    PARENT_URL,
    UNAVAILABLE,
    _filters,
    _reads,
    _table_url_re,
    clients,  # noqa: F401
)

NOT_FOUND = f"not_found: No row found in {DB}.judgments for the given URL"
NEXT_URL = "http://datasette:8001/zeeker-judgements/judgments.json?_next=2"


def _row(name: str = "Alpha") -> dict:
    return {
        "id": name,
        "citation": "[2026] SGHC 1",
        "case_name": name,
        "decision_date": "2026-01-01",
        "source_url": PARENT_URL,
        "summary": "s",
        "created_at": "2026-01-01T00:00:00",
    }


def _page(rows: list[dict], **fields: object) -> dict:
    return {"rows": rows, "next": None, "truncated": False, **fields}


async def _read(cursor: str | None = None):
    return await query_table(
        database=DB,
        table="judgments",
        filters=[Filter(column="source_url", op="exact", value=PARENT_URL)],
        cursor=cursor,
    )


# --- 1. query_table, first page ----------------------------------------------

FIRST_PAGE_SAYS_MORE = {
    "zero_rows_count_two": _page([], filtered_table_rows_count=2),
    "one_row_count_two": _page([_row()], filtered_table_rows_count=2),
    "two_rows_large_count": _page([_row("A"), _row("B")], filtered_table_rows_count=11108),
    "count_is_text": _page([_row()], filtered_table_rows_count="1"),
    "count_is_negative": _page([_row()], filtered_table_rows_count=-1),
    "count_is_bool": _page([_row()], filtered_table_rows_count=True),
}

# Signs of a further page that never reach the caller: `next_url` without
# `next`, and values of `next` / `truncated` the tool reads as "none".
FIRST_PAGE_SAYS_MORE |= {
    "only_next_url": _page([_row()], filtered_table_rows_count=1, next_url=NEXT_URL),
    "truncated_is_empty_text": _page([_row()], filtered_table_rows_count=1, truncated=""),
    "token_is_zero": _page([_row()], filtered_table_rows_count=1, next=0),
}

FIRST_PAGE_COMPLETE = {
    "count_matches": (_page([_row()], filtered_table_rows_count=1), 1),
    "count_null": (_page([_row()], filtered_table_rows_count=None), 1),
    "count_absent": (_page([_row()]), 1),
    "rows_only": ({"rows": [_row()]}, 1),
    "empty_zero": (_page([], filtered_table_rows_count=0), 0),
    "empty_null": (_page([], filtered_table_rows_count=None), 0),
    # A count below the rows returned is no evidence of further rows.
    "count_below": (_page([_row("A"), _row("B")], filtered_table_rows_count=1), 2),
}


@pytest.mark.usefixtures("clients")
@pytest.mark.parametrize("answer", FIRST_PAGE_SAYS_MORE.values(), ids=FIRST_PAGE_SAYS_MORE.keys())
async def test_first_page_is_not_complete_when_the_count_says_more(
    httpx_mock, answer, capsys
) -> None:
    httpx_mock.add_response(url=_table_url_re("judgments"), json=answer)
    with pytest.raises(ToolError) as exc:
        await _read()
    assert str(exc.value) == UNAVAILABLE
    out = capsys.readouterr().out
    assert "query_table_inconsistent_answer" in out
    assert PARENT_URL not in out


@pytest.mark.usefixtures("clients")
@pytest.mark.parametrize(
    ("answer", "rows"), FIRST_PAGE_COMPLETE.values(), ids=FIRST_PAGE_COMPLETE.keys()
)
async def test_first_page_that_is_complete_is_served(httpx_mock, answer, rows) -> None:
    httpx_mock.add_response(url=_table_url_re("judgments"), json=answer)
    page = await _read()
    assert len(page.data) == rows
    assert page.pagination.next_cursor is None and page.pagination.truncated is False


@pytest.mark.usefixtures("clients")
async def test_first_page_with_a_token_is_an_ordinary_page(httpx_mock) -> None:
    """More rows match, and the answer offers the continuation: served, with
    the cursor."""
    httpx_mock.add_response(
        url=_table_url_re("judgments"),
        json=_page([_row()], next="2026-01-01,Alpha", filtered_table_rows_count=7),
    )
    page = await _read()
    assert len(page.data) == 1
    assert page.pagination.next_cursor is not None


@pytest.mark.usefixtures("clients")
async def test_first_page_that_is_truncated_is_passed_through(httpx_mock) -> None:
    """The truncation flag already tells the caller the page is incomplete."""
    httpx_mock.add_response(
        url=_table_url_re("judgments"),
        json=_page([_row()], truncated=True, filtered_table_rows_count=7),
    )
    page = await _read()
    assert len(page.data) == 1
    assert page.pagination.truncated is True


@pytest.mark.usefixtures("clients")
@pytest.mark.parametrize("count", [7, 1, None])
async def test_continuation_page_with_zero_rows_is_an_ordinary_last_page(httpx_mock, count) -> None:
    """On a continuation page the count is the whole filtered set."""
    httpx_mock.add_response(
        url=_table_url_re("judgments"),
        json=_page([_row()], next="2026-01-01,Alpha", filtered_table_rows_count=7),
    )
    httpx_mock.add_response(
        url=_table_url_re("judgments"), json=_page([], filtered_table_rows_count=count)
    )
    first = await _read()
    last = await _read(cursor=first.pagination.next_cursor)
    assert last.data == []
    assert last.pagination.next_cursor is None


# --- 2. next_url without next ------------------------------------------------


@pytest.mark.parametrize("read", [0, 1])
def test_predicate_reads_next_url(read) -> None:
    assert upstream_answer.answer_shows_more({**EMPTY, "next_url": NEXT_URL}, read) is True


@pytest.mark.parametrize("value", [None, ""])
def test_predicate_ignores_an_empty_next_url(value) -> None:
    assert upstream_answer.answer_shows_more({**EMPTY, "next_url": value}, 0) is False


@pytest.mark.usefixtures("clients")
async def test_fetch_miss_with_only_next_url_is_not_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=_table_url_re("judgments"), json={**EMPTY, "next_url": NEXT_URL})
    with pytest.raises(ToolError) as exc:
        await fetch(database=DB, table="judgments", url=PARENT_URL)
    assert str(exc.value) == UNAVAILABLE


@pytest.mark.usefixtures("clients")
async def test_parent_miss_with_only_next_url_is_not_cached(httpx_mock) -> None:
    httpx_mock.add_response(url=_table_url_re("judgments"), json={**EMPTY, "next_url": NEXT_URL})
    httpx_mock.add_response(url=_table_url_re("judgments"), json=EMPTY)
    with pytest.raises(ToolError) as exc:
        await query_table(database=DB, table="judgments_fragments", filters=_filters())
    assert str(exc.value) == UNAVAILABLE
    again = await query_table(database=DB, table="judgments_fragments", filters=_filters())
    assert again.data == []
    assert _reads(httpx_mock, "judgments") == 2


# --- 3. pins -----------------------------------------------------------------


@pytest.mark.parametrize("value", [0, "", [], {}, 0.0])
def test_a_falsy_truncation_flag_that_is_not_false_reads_as_more(value) -> None:
    assert upstream_answer.answer_shows_more({**EMPTY, "truncated": value}, 0) is True


@pytest.mark.usefixtures("clients")
@pytest.mark.parametrize(
    "fields",
    [
        {"next": "VR3-MARKER"},
        {"next_url": "VR3-MARKER"},
        {"truncated": "VR3-MARKER"},
        {"filtered_table_rows_count": "VR3-MARKER"},
    ],
    ids=["next", "next_url", "truncated", "count"],
)
async def test_parent_miss_log_binds_names_only(httpx_mock, capsys, fields) -> None:
    httpx_mock.add_response(url=_table_url_re("judgments"), json={**EMPTY, **fields})
    with pytest.raises(ToolError) as exc:
        await query_table(database=DB, table="judgments_fragments", filters=_filters())
    assert str(exc.value) == UNAVAILABLE
    out = capsys.readouterr().out
    assert "fragment_parent_row_invalid" in out
    assert "VR3-MARKER" not in out and PARENT_URL not in out
