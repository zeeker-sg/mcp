"""PUB-1: the legacy config lookup maps are views of the catalog.

`tests/fixtures/catalog/legacy_config_maps.json` froze every legacy map BEFORE
it was derived from the declarations. Each derived map must equal its frozen
value, except for the corrections listed in `INTENDED_CORRECTIONS` — each one
a deliberate publication change with a reason. Anything else is a silent
change and fails here.
"""

from __future__ import annotations

import copy
import json
import pathlib

import pytest

from mcp_zeeker import config

FROZEN = json.loads(
    (pathlib.Path(__file__).parent / "fixtures" / "catalog" / "legacy_config_maps.json").read_text()
)["maps"]


def _encode(value):
    """Same encoding the frozen fixture used: tuple keys joined with '|',
    sets as sorted lists, tuples as lists."""
    if isinstance(value, dict):
        return {("|".join(k) if isinstance(k, tuple) else k): _encode(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    if isinstance(value, (list, tuple)):
        return [_encode(v) for v in value]
    return value


# (map name, JSON path of keys to the changed entry, new value or _REMOVED, reason)
_REMOVED = object()
_UNRESOLVED = (
    "sg-law-cookies.unresolved_terms is withdrawn (CAT-1): taxonomy bookkeeping "
    "with no source locator, so no row can be cited"
)
_NO_TITLE_NONE = (
    "search exclusion is now expressed by the absence of a RecordSearch "
    "declaration, not a title=None preview override"
)
_DESCRIBED = (
    "CAT-1: every approved table carries a nonempty description; upstream "
    "/-/metadata.json descriptions still win in list_tables/describe_table"
)


def _desc(db: str, table: str) -> tuple[str, tuple[str, ...], object, str]:
    return (
        "TABLE_DESCRIPTIONS",
        (db, table),
        config.CATALOG.table(db, table).description,
        _DESCRIBED,
    )


_NEWS_TABLES = (
    "acra_news",
    "agc_news",
    "ccs_news",
    "ipos_news",
    "judiciary_news",
    "mlaw_news",
    "mom_news",
    "pdpc_news",
)
_LOCATOR = (
    "EVID-1 (PR 8): every public table declares its citation locator, so a row "
    "without it is never served as evidence on any table"
)
_UNCONFIRMED = (
    "EVID-1 (PR 8): sg-gov-newsrooms licence metadata conflicts (LicenseStatus."
    "CONFLICTING); its licence is the non-granting fallback, its text process-only"
)
_NEWS_TEXT_WITHHELD = (
    "EVID-1 (PR 8): conflicting reuse terms — newsroom summaries are no longer "
    "shown by default (light projection, search preview and snippet)"
)


_PDPC_COPYRIGHT = (
    "Maintainer decision (27 December 2026): text lifted from the PDPC website is "
    "noted as government copyright, process-only, not as Open Data Licence material"
)
_GUIDANCE_SHOWN = (
    "Maintainer decision (27 December 2026): PDPC guidance summaries are shown the "
    "way enforcement decision summaries are (default columns, preview, snippet)"
)
_GUIDANCE_TABLES = ("guidance_by_topic", "regulatory_guidance")
_PDPC_POLICY = {
    "license": "Copyright Government of Singapore",
    "license_url": "https://www.pdpc.gov.sg/terms-and-conditions",
    "redistribution": "process-only",
    "source": "Personal Data Protection Commission (PDPC) Singapore",
}


def _encoded(name: str, key: object) -> object:
    return _encode(getattr(config, name)[key])


INTENDED_CORRECTIONS: list[tuple[str, tuple[str, ...], object, str]] = [
    ("LIGHT_COLUMNS", ("sg-law-cookies.unresolved_terms",), _REMOVED, _UNRESOLVED),
    ("SEARCH_BM25_WEIGHTS", ("sg-law-cookies.unresolved_terms",), _REMOVED, _UNRESOLVED),
    ("SEARCH_PREVIEW_OVERRIDES", ("sg-law-cookies.unresolved_terms",), _REMOVED, _UNRESOLVED),
    ("TABLE_DESCRIPTIONS", ("sg-law-cookies", "unresolved_terms"), _REMOVED, _UNRESOLVED),
    (
        "SEARCH_PREVIEW_OVERRIDES",
        ("zeeker-judgements.citation_principles",),
        _REMOVED,
        _NO_TITLE_NONE,
    ),
    _desc("zeeker-judgements", "judgments"),
    _desc("sglawwatch", "about_singapore_law"),
    _desc("sglawwatch", "headlines"),
    *(
        _desc("sg-gov-newsrooms", t)
        for t in (
            "acra_news",
            "agc_news",
            "ccs_news",
            "ipos_news",
            "judiciary_news",
            "mlaw_news",
            "mom_news",
            "pdpc_news",
        )
    ),
    # --- EVID-1 (PR 8) ---
    *(
        ("CITATION_LOCATOR_COLUMNS", ("|".join(k),), v, _LOCATOR)
        for k, v in config.CITATION_LOCATOR_COLUMNS.items()
        if k[1] not in ("guidance_by_topic", "regulatory_guidance")
    ),
    ("LICENSES", ("sg-gov-newsrooms",), _encode(config.LICENSE_UNCONFIRMED), _UNCONFIRMED),
    *(
        ("CONTENT_POLICIES", (f"pdpc|{t}",), _PDPC_POLICY, _PDPC_COPYRIGHT)
        for t in (
            "enforcement_decisions",
            "enforcement_decisions_fragments",
            "guidance_by_topic",
            "regulatory_guidance",
        )
    ),
    *(
        (
            "CONTENT_POLICIES",
            (f"sg-gov-newsrooms|{t}",),
            _encoded("CONTENT_POLICIES", ("sg-gov-newsrooms", t)),
            _UNCONFIRMED,
        )
        for t in _NEWS_TABLES
    ),
    *(
        (
            "LIGHT_COLUMNS",
            (f"pdpc.{t}",),
            ["title", "topic", "published_date", "page_url", "pdf_url", "summary"],
            _GUIDANCE_SHOWN,
        )
        for t in _GUIDANCE_TABLES
    ),
    *(
        (
            "SEARCH_PREVIEW_OVERRIDES",
            (f"pdpc.{t}",),
            {"date": "published_date", "summary": "summary", "url": "page_url"},
            _GUIDANCE_SHOWN,
        )
        for t in _GUIDANCE_TABLES
    ),
    *(
        (
            "LIGHT_COLUMNS",
            (f"sg-gov-newsrooms.{t}",),
            _encoded("LIGHT_COLUMNS", f"sg-gov-newsrooms.{t}"),
            _NEWS_TEXT_WITHHELD,
        )
        for t in _NEWS_TABLES
    ),
    *(
        (
            "SEARCH_PREVIEW_OVERRIDES",
            (f"sg-gov-newsrooms.{t}",),
            _encoded("SEARCH_PREVIEW_OVERRIDES", f"sg-gov-newsrooms.{t}"),
            _NEWS_TEXT_WITHHELD,
        )
        for t in _NEWS_TABLES
    ),
]


def _snippet_suppressed_expected() -> list[str]:
    # EVID-1 (PR 8): newsroom snippets are suppressed (_NEWS_TEXT_WITHHELD).
    # 27 December 2026: guidance snippets are no longer suppressed (_GUIDANCE_SHOWN).
    return sorted(
        {
            *FROZEN["SEARCH_SNIPPET_SUPPRESSED"],
            *(f"sg-gov-newsrooms.{t}" for t in _NEWS_TABLES),
        }
        - {f"pdpc.{t}" for t in _GUIDANCE_TABLES}
    )


def _expected(name: str):
    if name == "SEARCH_SNIPPET_SUPPRESSED":
        return _snippet_suppressed_expected()
    want = copy.deepcopy(FROZEN[name])
    for map_name, path, value, _reason in INTENDED_CORRECTIONS:
        if map_name != name:
            continue
        node = want
        for k in path[:-1]:
            node = node.setdefault(k, {})
        if value is _REMOVED:
            del node[path[-1]]
        else:
            node[path[-1]] = value
    return want


@pytest.mark.parametrize("name", sorted(FROZEN))
def test_map_equals_frozen_value_except_listed_corrections(name):
    assert _encode(getattr(config, name)) == _expected(name)


def test_every_correction_has_a_reason_and_targets_a_frozen_map():
    for map_name, path, _value, reason in INTENDED_CORRECTIONS:
        assert map_name in FROZEN, map_name
        assert path, map_name
        assert len(reason) > 20, (map_name, path)


def test_rrf_distinct_within_list_is_derived_and_unchanged() -> None:
    """Added on next/train after the freeze (EVID-1 verifier fix): derived from
    RecordSearch.distinct_within_list, pinned to its hand-written value."""
    assert config.SEARCH_RRF_DISTINCT_WITHIN_LIST == frozenset(
        {"pdpc.guidance_by_topic", "pdpc.regulatory_guidance"}
    )
