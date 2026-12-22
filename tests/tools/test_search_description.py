"""SRCH-1 — the search tool's scope sentences are generated from config.

Every allowed database must be named exactly once in the scope sentences of
the description and of the `databases` field, classified as default scope or
explicit-only from config.SEARCH_DEFAULT_DATABASES; sg-parliament must be
reachable; the Open Hansard attribution stays verbatim; the description still
ends with config.TOOL_TRAILER.

Also pins (regression) that sg-law-cookies.unresolved_terms and
zeeker-judgements.citation_principles stay out of search.
"""

from __future__ import annotations

import re

import httpx
import pytest
import pytest_httpx
from fastmcp.exceptions import ToolError

from mcp_zeeker import config
from mcp_zeeker.core.datasette_client import DatasetteClient
from mcp_zeeker.server import mcp
from mcp_zeeker.tools import search as search_module

_DEFAULT_SENTENCE = re.compile(r"By default searches the core corpora only: (.*?)\. ")
_EXPLICIT_SENTENCE = re.compile(
    r"specialist databases? (?:is|are) searched ONLY when explicitly listed in "
    r"`databases`: (.*?)(?= Searchable tables)"
)


def _mentions(text: str, database: str) -> int:
    return len(re.findall(rf"(?<![\w-]){re.escape(database)}(?![\w-])", text))


def test_every_allowed_database_has_one_blurb() -> None:
    assert set(config.SEARCH_DATABASE_BLURBS) == set(config.ALLOWED_DATABASES)
    assert set(config.SEARCH_DEFAULT_DATABASES) <= set(config.ALLOWED_DATABASES)


def test_description_names_every_database_once_in_the_right_sentence() -> None:
    description = search_module._SEARCH_DESCRIPTION
    default = _DEFAULT_SENTENCE.search(description).group(1)
    explicit = _EXPLICIT_SENTENCE.search(description).group(1)
    for database in config.ALLOWED_DATABASES:
        assert _mentions(description, database) == 1, database
        in_default = database in config.SEARCH_DEFAULT_DATABASES
        assert _mentions(default, database) == (1 if in_default else 0), database
        assert _mentions(explicit, database) == (0 if in_default else 1), database
        assert config.SEARCH_DATABASE_BLURBS[database] in description


def test_description_reaches_parliament_and_keeps_attribution_verbatim() -> None:
    description = search_module._SEARCH_DESCRIPTION
    explicit = _EXPLICIT_SENTENCE.search(description).group(1)
    assert "sg-parliament" in explicit
    assert config.OPEN_HANSARD_ATTRIBUTION in description
    assert ".)" not in description and ".." not in description


def test_description_tells_older_clients_failed_tables_means_incomplete() -> None:
    description = search_module._SEARCH_DESCRIPTION
    assert "failed_tables > 0" in description
    assert "incomplete" in description
    assert "narrower" in description


def test_description_ends_with_trailer() -> None:
    assert search_module._SEARCH_DESCRIPTION.endswith(config.TOOL_TRAILER)


def test_databases_field_classifies_every_database_once() -> None:
    text = search_module._databases_field_description()
    default, _, explicit = text.partition("List databases explicitly")
    for database in config.ALLOWED_DATABASES:
        assert _mentions(text, database) == 1, database
        in_default = database in config.SEARCH_DEFAULT_DATABASES
        assert _mentions(default, database) == (1 if in_default else 0), database
        assert _mentions(explicit, database) == (0 if in_default else 1), database


async def test_served_tool_uses_generated_text() -> None:
    tools = {tool.name: tool for tool in await mcp.list_tools()}
    served = tools["search"]
    assert served.description == search_module._SEARCH_DESCRIPTION
    assert (
        served.parameters["properties"]["databases"]["description"]
        == search_module._databases_field_description()
    )


def test_scope_sentences_follow_config(monkeypatch) -> None:
    """Adding a database to the default scope moves it between sentences."""
    monkeypatch.setattr(
        config,
        "SEARCH_DEFAULT_DATABASES",
        (*config.SEARCH_DEFAULT_DATABASES, "sg-parliament"),
    )
    sentences = search_module._scope_sentences()
    default = _DEFAULT_SENTENCE.search(sentences).group(1)
    assert "sg-parliament" in default
    assert "Two specialist databases are searched ONLY" in sentences


# ---------------------------------------------------------------------------
# Regression: unresolved_terms and citation_principles stay out of search
# ---------------------------------------------------------------------------

_EXCLUDED = {
    "sg-law-cookies": "unresolved_terms",
    "zeeker-judgements": "citation_principles",
}


def _db_url(name: str) -> str:
    return f"{config.UPSTREAM_URL.rstrip('/')}/{name}.json"


@pytest.fixture
async def datasette_client(httpx_mock: pytest_httpx.HTTPXMock):
    async with httpx.AsyncClient(base_url=config.UPSTREAM_URL) as http:
        dc = DatasetteClient(http)
        token = DatasetteClient.bind(dc)
        yield dc
        DatasetteClient.reset(token)


@pytest.mark.parametrize("mode", ["legacy", "bm25", "bm25_rrf"])
async def test_excluded_tables_never_searched(
    datasette_client, httpx_mock: pytest_httpx.HTTPXMock, monkeypatch, mode: str
) -> None:
    """Both tables carry an FTS index and default-resolvable title/url columns
    here, so only their title=None preview override keeps them out."""
    monkeypatch.setattr(config, "SEARCH_RANKING", mode)
    for database, table in _EXCLUDED.items():
        httpx_mock.add_response(
            url=_db_url(database),
            json={
                "tables": [
                    {
                        "name": table,
                        "hidden": False,
                        "count": 3,
                        "columns": ["title", "source_url", "term"],
                        "primary_keys": [],
                        "fts_table": f"{table}_fts",
                    }
                ]
            },
            is_reusable=True,
        )

    # Nothing in scope can be searched → an explicit error, never an empty
    # success (SRCH-2).
    with pytest.raises(ToolError) as exc_info:
        await search_module.search(query="x", databases=list(_EXCLUDED))
    assert str(exc_info.value) == "upstream_unavailable: all search targets failed"

    for request in httpx_mock.get_requests():
        for table in _EXCLUDED.values():
            assert table not in str(request.url)


def test_description_matches_the_fusion_identity() -> None:
    """EVID-1: with SEARCH_RRF_SEPARATE_SOURCES on (default) rows of different
    tables never fuse, so the description must not promise that a document
    found in several sources ranks higher; it says that they stay separate."""
    description = search_module._SEARCH_DESCRIPTION
    assert "multiple sources ranks higher" not in description
    assert "stay separate rows" in description
