"""Third review: an empty answer that contradicts itself is not a miss.

A lookup that sends no continuation token and gets zero rows back has found
nothing ONLY when the same answer does not say otherwise. A positive row
count, a continuation token, the truncation flag or a count that is not a
count all say "there is more than these rows": the answer is an upstream
failure (`upstream_unavailable`), never "no such parent" (which would be
cached) and never `not_found`.

A null or absent count is Datasette's own count query timing out. It says
nothing, so zero rows with no token and no truncation is still a genuine
miss.
"""

from __future__ import annotations

import pytest
from fastmcp.exceptions import ToolError

from mcp_zeeker.core import upstream_answer
from mcp_zeeker.tools.retrieval import fetch, query_table
from tests.tools.test_r2_parent_join import (
    DB,
    EMPTY,
    PARENT_URL,
    UNAVAILABLE,
    _filters,
    _fragments,
    _good_parent,
    _reads,
    _table_url_re,
    clients,  # noqa: F401
)

NOT_FOUND = f"not_found: No row found in {DB}.judgments for the given URL"

# Fields that make an empty answer contradict itself.
CONTRADICTIONS = {
    "positive_count": {"filtered_table_rows_count": 1},
    "large_count": {"filtered_table_rows_count": 11108},
    "continuation": {"next": "another-page"},
    "truncated": {"truncated": True},
    "count_and_token": {"filtered_table_rows_count": 2, "next": "another-page"},
    "count_is_text": {"filtered_table_rows_count": "1"},
    "count_is_negative": {"filtered_table_rows_count": -1},
    "count_is_bool": {"filtered_table_rows_count": True},
    "count_is_float": {"filtered_table_rows_count": 1.0},
    "token_is_number": {"next": 0},
    "truncated_is_text": {"truncated": "yes"},
}

# Answers that are a genuine miss: zero rows and nothing saying otherwise.
GENUINE = {
    "zero_count": EMPTY,
    "null_count": {**EMPTY, "filtered_table_rows_count": None},
    "count_absent": {"rows": [], "next": None, "truncated": False},
    "rows_only": {"rows": []},
    "empty_token": {**EMPTY, "next": ""},
    "null_truncated": {**EMPTY, "truncated": None},
}


# --- the predicate -----------------------------------------------------------


@pytest.mark.parametrize("fields", CONTRADICTIONS.values(), ids=CONTRADICTIONS.keys())
def test_predicate_flags_a_contradicted_empty_answer(fields):
    assert upstream_answer.answer_shows_more({**EMPTY, **fields}, 0) is True


@pytest.mark.parametrize("answer", GENUINE.values(), ids=GENUINE.keys())
def test_predicate_accepts_a_genuine_empty_answer(answer):
    assert upstream_answer.answer_shows_more(answer, 0) is False


@pytest.mark.parametrize(
    ("count", "read", "expected"),
    [
        (1, 1, False),
        (2, 2, False),
        (2, 1, True),
        (3, 2, True),
        # A count below the rows read is no evidence of FURTHER rows.
        (0, 1, False),
        (None, 1, False),
    ],
)
def test_predicate_compares_the_count_with_the_rows_read(count, read, expected):
    answer = {"rows": [], "next": None, "truncated": False, "filtered_table_rows_count": count}
    assert upstream_answer.answer_shows_more(answer, read) is expected


# --- the parent lookup -------------------------------------------------------


@pytest.mark.usefixtures("clients")
@pytest.mark.parametrize("fields", CONTRADICTIONS.values(), ids=CONTRADICTIONS.keys())
async def test_contradicted_parent_miss_fails_and_is_not_cached(httpx_mock, fields):
    parent = _table_url_re("judgments")
    httpx_mock.add_response(url=parent, json={**EMPTY, **fields})
    httpx_mock.add_response(url=parent, json=_good_parent())
    httpx_mock.add_response(url=_table_url_re("judgments_fragments"), json=_fragments())

    with pytest.raises(ToolError) as exc:
        await query_table(database=DB, table="judgments_fragments", filters=_filters())
    assert str(exc.value) == UNAVAILABLE

    # Upstream recovered: the parent is read again and its passages served.
    recovered = await query_table(database=DB, table="judgments_fragments", filters=_filters())
    assert len(recovered.data) == 1
    assert _reads(httpx_mock, "judgments") == 2


@pytest.mark.usefixtures("clients")
@pytest.mark.parametrize("answer", GENUINE.values(), ids=GENUINE.keys())
async def test_genuine_parent_miss_is_still_cached(httpx_mock, answer):
    httpx_mock.add_response(url=_table_url_re("judgments"), json=answer)
    for _ in range(2):
        result = await query_table(database=DB, table="judgments_fragments", filters=_filters())
        assert result.data == []
    assert _reads(httpx_mock, "judgments") == 1


@pytest.mark.usefixtures("clients")
async def test_contradicted_parent_miss_logs_names_only(httpx_mock, capsys):
    httpx_mock.add_response(
        url=_table_url_re("judgments"), json={**EMPTY, "filtered_table_rows_count": 1}
    )
    with pytest.raises(ToolError):
        await query_table(database=DB, table="judgments_fragments", filters=_filters())
    out = capsys.readouterr().out
    assert "fragment_parent_row_invalid" in out
    assert PARENT_URL not in out
    assert "2026_SGHC_1" not in out


# --- fetch -------------------------------------------------------------------


@pytest.mark.usefixtures("clients")
@pytest.mark.parametrize("fields", CONTRADICTIONS.values(), ids=CONTRADICTIONS.keys())
async def test_fetch_contradicted_miss_is_not_not_found(httpx_mock, fields):
    httpx_mock.add_response(url=_table_url_re("judgments"), json={**EMPTY, **fields})
    with pytest.raises(ToolError) as exc:
        await fetch(database=DB, table="judgments", url=PARENT_URL)
    assert str(exc.value) == UNAVAILABLE


@pytest.mark.usefixtures("clients")
@pytest.mark.parametrize("answer", GENUINE.values(), ids=GENUINE.keys())
async def test_fetch_genuine_miss_is_still_not_found(httpx_mock, answer):
    httpx_mock.add_response(url=_table_url_re("judgments"), json=answer)
    with pytest.raises(ToolError) as exc:
        await fetch(database=DB, table="judgments", url=PARENT_URL)
    assert str(exc.value) == NOT_FOUND


@pytest.mark.usefixtures("clients")
async def test_fetch_contradicted_miss_logs_names_only(httpx_mock, capsys):
    httpx_mock.add_response(url=_table_url_re("judgments"), json={**EMPTY, "next": "another-page"})
    with pytest.raises(ToolError):
        await fetch(database=DB, table="judgments", url=PARENT_URL)
    out = capsys.readouterr().out
    assert "fetch_inconsistent_answer" in out
    assert PARENT_URL not in out
    assert "another-page" not in out
