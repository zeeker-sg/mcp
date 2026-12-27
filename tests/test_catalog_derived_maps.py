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
]


def _expected(name: str):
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
