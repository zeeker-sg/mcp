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
INTENDED_CORRECTIONS: list[tuple[str, tuple[str, ...], object, str]] = []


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
