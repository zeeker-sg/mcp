"""Text terms recorded for material taken from the PDPC website.

The maintainer decided on 27 December 2026 that text lifted from the PDPC —
enforcement decision passages, enforcement decision summaries and guidance
summaries — is noted as "Copyright Government of Singapore", not as Singapore
Open Data Licence material. The note carries no reuse grant, so the text
policy is `process-only`, as for every other copyright notice in the catalog.

The wire emission of a table's policy beside its heavy text is covered by
tests/test_content_policy_emission.py, which is parametrized over
`config.CONTENT_POLICIES`; this file pins what that map says for the PDPC.
"""

from __future__ import annotations

import pytest

from mcp_zeeker import config
from mcp_zeeker.core.catalog import Operation, SummaryOrigin

PDPC_TEXT_TABLES = (
    "enforcement_decisions",
    "enforcement_decisions_fragments",
    "guidance_by_topic",
    "regulatory_guidance",
)

EXPECTED_POLICY = {
    "source": "Personal Data Protection Commission (PDPC) Singapore",
    "license": "Copyright Government of Singapore",
    "license_url": "https://www.pdpc.gov.sg/terms-and-conditions",
    "redistribution": "process-only",
}


def test_the_pdpc_tables_are_the_ones_this_file_covers() -> None:
    served = {t.table for t in config.CATALOG.tables if t.database == "pdpc" and t.operations}
    assert served == set(PDPC_TEXT_TABLES)


@pytest.mark.parametrize("table", PDPC_TEXT_TABLES)
def test_pdpc_text_is_noted_as_government_copyright(table: str) -> None:
    decl = config.CATALOG.table("pdpc", table)
    assert decl.content_policy is not None
    assert decl.content_policy.as_dict() == EXPECTED_POLICY
    assert config.CONTENT_POLICIES[("pdpc", table)] == EXPECTED_POLICY
    assert decl.text_policy == "process-only"


def test_no_pdpc_text_is_offered_under_an_open_licence() -> None:
    for (database, _table), policy in config.CONTENT_POLICIES.items():
        if database != "pdpc":
            continue
        assert "Open Data" not in policy["license"]
        assert "CC-BY" not in policy["license"]
        assert policy["redistribution"] != "allowed"


def test_the_note_does_not_guess_who_wrote_the_enforcement_summary() -> None:
    """Only the guidance summaries were confirmed as the PDPC's own text."""
    assert (
        config.CATALOG.table("pdpc", "enforcement_decisions").summary_origin
        is SummaryOrigin.UNKNOWN
    )


GUIDANCE_TABLES = ("guidance_by_topic", "regulatory_guidance")


@pytest.mark.parametrize("table", GUIDANCE_TABLES)
def test_guidance_summary_is_shown_like_an_enforcement_summary(table: str) -> None:
    """Maintainer decision (27 December 2026): show the guidance summary in
    search results and in the default columns, as enforcement summaries are."""
    decl = config.CATALOG.table("pdpc", table)
    enforcement = config.CATALOG.table("pdpc", "enforcement_decisions")
    assert "summary" in decl.light and "summary" in enforcement.light
    assert "summary" in config.LIGHT_COLUMNS[f"pdpc.{table}"]
    assert decl.record_search is not None
    assert decl.record_search.snippet is True
    assert decl.record_search.preview.get("summary", "summary") == "summary"
    assert f"pdpc.{table}" not in config.SEARCH_SNIPPET_SUPPRESSED


@pytest.mark.parametrize("table", GUIDANCE_TABLES)
def test_guidance_passage_search_and_url_fetch_stay_closed(table: str) -> None:
    ops = config.CATALOG.table("pdpc", table).operations
    assert Operation.SEARCH_PASSAGE not in ops
    assert Operation.URL_FETCH not in ops
    assert f"pdpc.{table}" not in config.URL_COLUMNS
