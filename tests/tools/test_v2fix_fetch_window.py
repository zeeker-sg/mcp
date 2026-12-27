"""R03 / R04 siblings (verifier V1): fetch on a declared-unique URL.

Invariant (R03): `fetch` on a table whose URL is a declared unique key returns
a record only when the answer shows it is the ONLY record stored at exactly
that URL. The lookup asks for `_size=2`. Before this fix, rows at another URL
were dropped and only the rest were counted, so a stray row filling one of the
two slots hid a second record at exactly the URL: with one stray and one exact
row returned, the exact row was served as unique although upstream said more
rows matched (or offered a continuation, or gave no count). Now, when stray
rows were dropped from an answer that may hold more rows than it returned, a
unique-URL fetch fails with `upstream_unavailable` (the answer cannot settle
the question; nothing the caller sent is echoed). Other URL-keyed tables keep
the legacy first-row answer.

Invariant (R04): `fetch` decides citability on the public field values the
citation is rendered from — a locator value upstream returns for a hidden
column never makes a row citable.
"""

from __future__ import annotations

import pytest
import pytest_httpx
from fastmcp.exceptions import ToolError

from mcp_zeeker import config
from tests.tools.test_r2_parent_join import (  # noqa: F401 — fixture re-use
    DB,
    UNAVAILABLE,
    _table_url_re,
    clients,
)

URL = "https://www.elitigation.sg/gd/s/2026_SGHC_1"


def _row(name: str, url: str) -> dict:
    return {
        "id": name,
        "citation": "[2026] SGHC 1",
        "case_name": name,
        "decision_date": "2026-01-01",
        "source_url": url,
        "summary": "s",
        "created_at": "2026-01-01T00:00:00",
    }


def _answer(rows: list[dict], *, count: object, next_token: object = None) -> dict:
    return {
        "rows": rows,
        "next": next_token,
        "truncated": False,
        "filtered_table_rows_count": count,
    }


STRAY = _row("Stray", URL.upper())
EXACT = _row("Alpha", URL)

# A stray row and an exact row fill the two-row window, and the answer does
# not show that nothing else matched.
UNSETTLED = {
    "count_says_more": _answer([STRAY, EXACT], count=3),
    "count_unknown": _answer([STRAY, EXACT], count=None),
    "continuation": _answer([STRAY, EXACT], count=2, next_token="2"),
    "count_malformed": _answer([STRAY, EXACT], count="2"),
}


@pytest.mark.usefixtures("clients")
@pytest.mark.parametrize("shape", list(UNSETTLED))
async def test_stray_row_in_a_full_window_does_not_make_a_unique_answer(
    httpx_mock: pytest_httpx.HTTPXMock, shape: str
) -> None:
    from mcp_zeeker.tools.retrieval import fetch

    httpx_mock.add_response(url=_table_url_re("judgments"), json=UNSETTLED[shape])
    with pytest.raises(ToolError) as exc:
        await fetch(database=DB, table="judgments", url=URL)
    assert str(exc.value) == UNAVAILABLE
    assert URL not in str(exc.value) and URL.upper() not in str(exc.value)


@pytest.mark.usefixtures("clients")
async def test_stray_row_with_a_settled_count_serves_the_exact_row(
    httpx_mock: pytest_httpx.HTTPXMock,
) -> None:
    """Control: the answer says exactly the two returned rows matched, one of
    them stray — the exact row is the only record at that URL."""
    from mcp_zeeker.tools.retrieval import fetch

    httpx_mock.add_response(url=_table_url_re("judgments"), json=_answer([STRAY, EXACT], count=2))
    envelope = await fetch(database=DB, table="judgments", url=URL)
    assert [r["case_name"] for r in envelope.data] == ["Alpha"]


@pytest.mark.usefixtures("clients")
async def test_hidden_locator_value_never_makes_a_fetched_row_citable(
    httpx_mock: pytest_httpx.HTTPXMock, monkeypatch
) -> None:
    """R04 on fetch: with the declared locator a hidden column, the URL that
    upstream returns in it does not make the row citable."""
    from mcp_zeeker.tools.retrieval import fetch

    locators = dict(config.CITATION_LOCATOR_COLUMNS)
    locators[(DB, "judgments")] = "id"  # `id` is hidden on every table
    monkeypatch.setattr(config, "CITATION_LOCATOR_COLUMNS", locators)
    row = _row("Alpha", URL)
    row["id"] = "https://www.elitigation.sg/gd/s/hidden"
    httpx_mock.add_response(url=_table_url_re("judgments"), json=_answer([row], count=1))
    with pytest.raises(ToolError) as exc:
        await fetch(database=DB, table="judgments", url=URL)
    assert str(exc.value) == UNAVAILABLE
