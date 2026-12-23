"""Backward-compatibility of tool/prompt definitions vs the frozen legacy baseline (3171d2f).

This is NOT an equality check. Later PRs may add optional arguments (collections,
include_coverage, view, q, cursor, ...) and optional output properties; they may not
break anything a legacy client relied on. Fixtures: tests/fixtures/contract/legacy_3171d2f.
"""

from __future__ import annotations

import json

import pytest

from mcp_zeeker import config
from tests.perf import compat as compat_module
from tests.perf.compat import check_compatible
from tests.perf.contract import capture_prompts, capture_tools
from tests.perf.harness import CONTRACT_DIR

LEGACY_TOOLS = {t["name"]: t for t in json.loads((CONTRACT_DIR / "tools.json").read_text())}
LEGACY_PROMPTS = {p["name"]: p for p in json.loads((CONTRACT_DIR / "prompts.json").read_text())}
SIX = ["describe_table", "fetch", "list_databases", "list_tables", "query_table", "search"]


@pytest.fixture
async def current_tools(mcp_client):
    return {t["name"]: t for t in await capture_tools(mcp_client)}


@pytest.fixture
async def current_prompts(mcp_client):
    return {p["name"]: p for p in await capture_prompts(mcp_client)}


def test_legacy_fixture_has_the_six_tools():
    assert sorted(LEGACY_TOOLS) == SIX


@pytest.mark.parametrize("name", SIX)
async def test_tool_input_schema_backward_compatible(current_tools, name):
    """Test A: legacy props keep type+default, optional stays optional, new props are optional."""
    assert name in current_tools, f"legacy tool {name} disappeared"
    old, new = LEGACY_TOOLS[name]["inputSchema"], current_tools[name]["inputSchema"]
    assert new["type"] == "object"  # flat object schema (COMPAT-1)
    assert new.get("additionalProperties") is False  # strict validators
    errs = check_compatible(old, new, old, new, name, output=False)
    assert not errs, "\n".join(errs)
    # explicit restatement of the headline rules, so a checker bug cannot hide them:
    old_req, new_req = set(old.get("required", [])), set(new.get("required", []))
    assert new_req <= old_req, f"new required args: {new_req - old_req}"
    for prop, spec in old["properties"].items():
        assert prop in new["properties"]
        assert spec.get("default", "<none>") == new["properties"][prop].get("default", "<none>")


@pytest.mark.parametrize("name", SIX)
async def test_tool_annotations_and_trailer_unchanged(current_tools, name):
    assert current_tools[name]["annotations"] == LEGACY_TOOLS[name]["annotations"]
    ann = current_tools[name]["annotations"]
    assert ann["readOnlyHint"] is True
    assert ann["idempotentHint"] is True
    assert ann["openWorldHint"] is True
    assert current_tools[name]["description"].endswith(config.TOOL_TRAILER)


@pytest.mark.parametrize("name", SIX)
async def test_tool_output_schema_backward_compatible(current_tools, name):
    """Test B: every legacy output property keeps its type; new optional ones are allowed."""
    old, new = LEGACY_TOOLS[name]["outputSchema"], current_tools[name]["outputSchema"]
    errs = check_compatible(old, new, old, new, f"{name}.output", output=True)
    assert not errs, "\n".join(errs)


async def test_no_tool_lost_or_renamed(current_tools):
    assert set(SIX) <= set(current_tools)


@pytest.mark.parametrize("name", sorted(LEGACY_PROMPTS))
async def test_prompts_backward_compatible(current_prompts, name):
    assert name in current_prompts, f"legacy prompt {name} disappeared"
    old = {a["name"]: a for a in LEGACY_PROMPTS[name]["arguments"]}
    new = {a["name"]: a for a in current_prompts[name]["arguments"]}
    for arg, spec in old.items():
        assert arg in new, f"{name}: legacy argument {arg} removed"
        assert bool(new[arg]["required"]) == bool(spec["required"]), (
            f"{name}.{arg} required changed"
        )
    for arg, spec in new.items():
        if arg not in old:
            assert not spec["required"], f"{name}: new argument {arg} must be optional"


# -- the checker itself must be able to fail --------------------------------------


def _schema(props, required=()):
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": props,
        "required": list(required),
    }


@pytest.mark.parametrize(
    "new_props,new_req,needle",
    [
        ({}, [], "removed"),
        ({"a": {"type": "integer", "default": 1}}, [], "type"),
        ({"a": {"type": "string", "default": "y"}}, [], "default"),
        ({"a": {"type": "string", "default": "x"}}, ["a"], "became required"),
        (
            {"a": {"type": "string", "default": "x"}, "b": {"type": "string"}},
            ["b"],
            "must be optional",
        ),
    ],
)
def test_checker_rejects_breaking_changes(new_props, new_req, needle):
    old = _schema({"a": {"type": "string", "default": "x"}})
    errs = check_compatible(
        old, _schema(new_props, new_req), old, _schema(new_props, new_req), "t", output=False
    )
    assert any(needle in e for e in errs), errs


def test_checker_allows_new_optional_property():
    old = _schema({"a": {"type": "string", "default": "x"}})
    new = _schema(
        {
            "a": {"type": "string", "default": "x"},
            "b": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
        }
    )
    assert check_compatible(old, new, old, new, "t", output=False) == []


# -- output mode: a previously required field must stay required (review comment 18) ------
#
# A strict legacy client validates responses against the schema it saw; a field that was
# always present may be relied on. Input mode is the mirror image (nothing NEWLY required);
# output mode forbids *dropping* a requirement, at every nesting level.


def _out(props, required):
    return {"type": "object", "properties": props, "required": list(required)}


def _out_errors(old, new):
    return check_compatible(old, new, old, new, "t", output=True)


def test_output_checker_rejects_top_level_required_dropped():
    props = {"data": {"type": "array"}, "provenance": {"type": "object"}}
    old = _out(props, ["data", "provenance"])
    errs = _out_errors(old, _out(props, []))
    assert any("data" in e and "no longer required" in e for e in errs), errs
    assert any("provenance" in e and "no longer required" in e for e in errs), errs


def test_output_checker_rejects_nested_object_required_dropped():
    inner_props = {"hits": {"type": "integer"}, "tables": {"type": "integer"}}
    old = _out({"pagination": _out(inner_props, ["hits", "tables"])}, ["pagination"])
    new = _out({"pagination": _out(inner_props, ["hits"])}, ["pagination"])
    errs = _out_errors(old, new)
    assert any("pagination.tables" in e and "no longer required" in e for e in errs), errs


def test_output_checker_rejects_array_item_required_dropped():
    item = {"citation": {"type": "string"}, "url": {"type": "string"}}
    old = _out({"data": {"type": "array", "items": _out(item, ["citation", "url"])}}, ["data"])
    new = _out({"data": {"type": "array", "items": _out(item, ["citation"])}}, ["data"])
    errs = _out_errors(old, new)
    assert any("data[].url" in e and "no longer required" in e for e in errs), errs


def test_output_checker_rejects_referenced_definition_required_dropped():
    def _root(required):
        defn = _out({"id": {"type": "string"}, "label": {"type": "string"}}, required)
        return {
            "type": "object",
            "properties": {"item": {"$ref": "#/$defs/Item"}},
            "required": ["item"],
            "$defs": {"Item": defn},
        }

    old, new = _root(["id", "label"]), _root(["id"])
    errs = _out_errors(old, new)
    assert any("item.label" in e and "no longer required" in e for e in errs), errs


def test_output_checker_rejects_anyof_branch_required_dropped():
    def _root(required):
        branch = _out({"a": {"type": "string"}, "b": {"type": "string"}}, required)
        return {"anyOf": [branch, {"type": "null"}]}

    old, new = _root(["a", "b"]), _root(["a"])
    assert _out_errors(old, new), "dropping a required field inside an anyOf branch must be flagged"


def test_output_checker_allows_optional_coverage_metadata_on_search():
    """Adding OPTIONAL properties (e.g. pagination.coverage) must stay compatible."""
    old = LEGACY_TOOLS["search"]["outputSchema"]
    new = json.loads(json.dumps(old))
    pag = _deref_pagination(new)
    pag["properties"]["coverage"] = {
        "anyOf": [
            {"type": "object", "properties": {"state": {"type": "string"}}},
            {"type": "null"},
        ],
        "default": None,
    }
    assert pag["properties"]["coverage"] and "coverage" not in pag.get("required", [])
    assert _out_errors(old, new) == []


def test_output_checker_rejects_dropping_data_and_provenance_from_search_schema():
    """The exact reproduction from review comment 18 against the frozen search schema."""
    old = LEGACY_TOOLS["search"]["outputSchema"]
    assert {"data", "provenance"} <= set(old["required"])
    new = json.loads(json.dumps(old))
    new["required"] = [r for r in new["required"] if r not in ("data", "provenance")]
    errs = _out_errors(old, new)
    assert any(".data:" in e and "no longer required" in e for e in errs), errs
    assert any(".provenance:" in e and "no longer required" in e for e in errs), errs


def test_input_mode_still_allows_loosening_required():
    """Input direction is the opposite: making a required argument optional is compatible."""
    props = {"a": {"type": "string"}}
    old, new = _out(props, ["a"]), _out(props, [])
    assert check_compatible(old, new, old, new, "t", output=False) == []


def _deref_pagination(schema):
    """Locate the object schema holding `next_cursor` (the pagination block) in place."""
    stack = [schema]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if "next_cursor" in node.get("properties", {}):
                return node
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    raise AssertionError("no pagination block in schema")


# -- R17: every keyword the served schemas use, compared at every level ---------------
#
# Invariant: the gate flags any schema change that could make a previously valid
# response invalid, at every nesting level and through every schema construct the
# served schemas use. A keyword the checker does not compare is reported, never
# ignored.

_IGNORED = {
    "title",
    "description",
    "examples",
    "$defs",
    "definitions",
    "$comment",
    "$schema",
    "$id",
    "deprecated",
    "readOnly",
    "writeOnly",
}


def _keywords(node, acc: set) -> set:
    """Every JSON Schema keyword used in `node` (property names excluded)."""
    if isinstance(node, dict):
        for key, value in node.items():
            acc.add(key)
            if key in ("properties", "patternProperties", "$defs", "definitions"):
                for sub in value.values():
                    _keywords(sub, acc)
            elif key not in ("default", "examples", "const", "enum"):
                _keywords(value, acc)
    elif isinstance(node, list):
        for item in node:
            _keywords(item, acc)
    return acc


async def test_every_keyword_of_the_served_schemas_is_compared(current_tools):
    used = set()
    for tool in [*current_tools.values(), *LEGACY_TOOLS.values()]:
        _keywords(tool["outputSchema"], used)
        _keywords(tool["inputSchema"], used)
    assert used - compat_module.COMPARED_KEYS - _IGNORED == set(), (
        "a served keyword the gate ignores"
    )


def _find(schema, name):
    """The (dereferenced, in place) property schema called `name`."""
    stack = [schema]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            props = node.get("properties", {})
            if name in props:
                target = props[name]
                if "$ref" in target:
                    target = schema
                    for part in props[name]["$ref"][2:].split("/"):
                        target = target[part]
                return target
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    raise AssertionError(f"no property {name}")


def _dict_value_schema(node):
    """The value schema of an object-or-null dictionary property."""
    for branch in node.get("anyOf", [node]):
        if isinstance(branch.get("additionalProperties"), dict):
            return branch["additionalProperties"]
    raise AssertionError("no dictionary value schema")


@pytest.mark.parametrize("against", ["legacy", "served"])
async def test_gate_rejects_dictionary_value_type_change(current_tools, against):
    """The R17 reproduction: `upstream_total_hits` values integer -> string."""
    old = LEGACY_TOOLS["search"]["outputSchema"]
    base = current_tools["search"]["outputSchema"] if against == "served" else old
    new = json.loads(json.dumps(base))
    value = _dict_value_schema(_find(new, "upstream_total_hits"))
    assert value["type"] == "integer"
    value["type"] = "string"
    errs = _out_errors(old, new)
    assert any("upstream_total_hits" in e and "type" in e for e in errs), errs


def _dict(extra=None, *, absent=False):
    node = {"type": "object"}
    if not absent:
        node["additionalProperties"] = extra
    return _out({"m": node}, ["m"])


@pytest.mark.parametrize(
    "old_extra,new_extra,output,flagged",
    [
        ({"type": "integer"}, {"type": "integer"}, True, False),
        ({"type": "integer"}, {"type": "string"}, True, True),
        ({"type": "integer"}, {"type": "string"}, False, True),
        ({"type": "integer"}, False, True, True),
        ({"type": "integer"}, "<absent>", True, True),
        ({"type": "integer"}, "<absent>", False, False),
        ("<absent>", {"type": "integer"}, True, True),
        ("<absent>", False, True, True),
        ("<absent>", "<absent>", True, False),
        (True, "<absent>", True, False),
        (False, False, True, False),
        (False, "<absent>", True, True),
        (False, {"type": "integer"}, True, True),
    ],
)
def test_additional_properties_matrix(old_extra, new_extra, output, flagged):
    """False vs a value schema vs absent, in both directions."""

    def build(extra):
        return _dict(absent=True) if extra == "<absent>" else _dict(extra)

    old, new = build(old_extra), build(new_extra)
    errs = check_compatible(old, new, old, new, "t", output=output)
    assert bool(errs) is flagged, errs


def test_added_key_must_accept_the_legacy_value_schema():
    """A named property added where the legacy schema validated the key by its
    value schema must still accept what that schema accepted."""
    old = _out({"m": {"type": "object", "additionalProperties": {"type": "integer"}}}, [])
    new = json.loads(json.dumps(old))
    new["properties"]["m"]["properties"] = {"x": {"type": "string"}}
    assert any("t.m.x" in e for e in _out_errors(old, new))
    new["properties"]["m"]["properties"] = {"x": {"type": "integer"}}
    assert _out_errors(old, new) == []


_INT = {"type": "integer"}
_NULLABLE = {"anyOf": [{"type": "integer"}, {"type": "null"}]}

# (old fragment, new fragment, keyword) — each new fragment narrows the old one.
_NARROWINGS = [
    ({"type": "array", "items": _INT}, {"type": "array", "items": {"type": "string"}}, "items"),
    ({"type": "array"}, {"type": "array", "items": _INT}, "items added"),
    (
        {"type": "array", "prefixItems": [_INT]},
        {"type": "array", "prefixItems": [{"type": "string"}]},
        "prefixItems",
    ),
    ({"type": "array"}, {"type": "array", "prefixItems": [_INT]}, "prefixItems added"),
    (_NULLABLE, {"anyOf": [{"type": "string"}, {"type": "null"}]}, "anyOf"),
    (_NULLABLE, _INT, "anyOf nullability dropped"),
    ({"oneOf": [_INT]}, {"oneOf": [_INT, {"type": "number"}]}, "oneOf branch added"),
    ({"type": "integer"}, {"type": "integer", "allOf": [{"minimum": 1}]}, "allOf added"),
    ({"type": ["integer", "null"]}, {"type": ["integer"]}, "type array"),
    ({"type": "string"}, {"type": "string", "enum": ["a"]}, "enum added"),
    ({"type": "string", "enum": ["a", "b"]}, {"type": "string", "enum": ["a"]}, "enum lost"),
    ({"type": "string"}, {"type": "string", "const": "a"}, "const"),
    ({"type": "string"}, {"type": "string", "format": "uri"}, "format"),
    ({"type": "string"}, {"type": "string", "pattern": "^a"}, "pattern"),
    ({"type": "integer"}, {"type": "integer", "minimum": 0}, "minimum"),
    ({"type": "integer"}, {"type": "integer", "exclusiveMaximum": 9}, "exclusiveMaximum"),
    ({"type": "integer"}, {"type": "integer", "multipleOf": 2}, "multipleOf"),
    ({"type": "string", "maxLength": 9}, {"type": "string", "maxLength": 3}, "maxLength"),
    ({"type": "array"}, {"type": "array", "maxItems": 3}, "maxItems added"),
    ({"type": "array"}, {"type": "array", "minItems": 1}, "minItems"),
    ({"type": "array"}, {"type": "array", "uniqueItems": True}, "uniqueItems"),
    ({"type": "object"}, {"type": "object", "minProperties": 1}, "minProperties"),
    ({"type": "object"}, {"type": "object", "maxProperties": 1}, "maxProperties"),
    (
        {"type": "object", "patternProperties": {"^a": _INT}},
        {"type": "object", "patternProperties": {"^a": {"type": "string"}}},
        "patternProperties",
    ),
    ({"type": "object"}, {"type": "object", "patternProperties": {"^a": _INT}}, "pattern added"),
    (
        _out({"a": _INT}, []),
        _out({"a": _INT}, ["a"]),
        "required added",
    ),
    (_out({}, []), _out({"b": _INT}, ["b"]), "new required property"),
    ({"type": "integer"}, {"type": "integer", "not": {"const": 0}}, "uncompared keyword"),
    ({"type": "integer"}, {"type": "integer", "anyOf": [{"minimum": 1}]}, "anyOf added"),
    (
        {"type": "object"},
        {"type": "object", "properties": {"x": {"type": "string"}}},
        "typed property on an open object",
    ),
]


@pytest.mark.parametrize("against", ["legacy", "served"])
async def test_gate_rejects_a_typed_property_on_the_open_row_shape(current_tools, against):
    """`data[]` rows are open objects: a legacy row could carry any key with any
    value, so naming a key with a type narrows what a row may hold."""
    old = LEGACY_TOOLS["search"]["outputSchema"]
    base = current_tools["search"]["outputSchema"] if against == "served" else old
    new = json.loads(json.dumps(base))
    rows = _deref_data_items(new)
    assert rows.get("additionalProperties", True) is not False
    rows.setdefault("properties", {})["title"] = {"type": "string"}
    errs = _out_errors(old, new)
    assert any("data[].title" in e for e in errs), errs


def _deref_data_items(schema):
    return schema["properties"]["data"]["items"]


@pytest.mark.parametrize("old_frag,new_frag,keyword", _NARROWINGS, ids=[k for *_, k in _NARROWINGS])
@pytest.mark.parametrize("where", ["top", "nested", "items", "dict", "ref", "anyOf"])
def test_gate_rejects_each_narrowing_at_every_level(old_frag, new_frag, keyword, where):
    """One mutation per compared keyword, placed at every nesting construct."""

    def wrap(frag):
        if where == "top":
            return frag
        if where == "nested":
            return _out({"p": _out({"q": frag}, ["q"])}, ["p"])
        if where == "items":
            return _out({"rows": {"type": "array", "items": frag}}, ["rows"])
        if where == "dict":
            return _out({"m": {"type": "object", "additionalProperties": frag}}, ["m"])
        if where == "ref":
            return {
                "type": "object",
                "properties": {"r": {"$ref": "#/$defs/R"}},
                "required": ["r"],
                "$defs": {"R": frag},
            }
        return {"anyOf": [_out({"x": frag}, ["x"]), {"type": "null"}]}

    old, new = wrap(json.loads(json.dumps(old_frag))), wrap(json.loads(json.dumps(new_frag)))
    assert check_compatible(old, old, old, old, "t", output=True) == []
    for output in (True, False):
        assert check_compatible(old, new, old, new, "t", output=output), (keyword, where, output)


_V = {"type": "integer", "minimum": 0}


@pytest.mark.parametrize(
    "sibling",
    [{"minimum": 5}, {"type": "string"}, {"maximum": -1}, {"enum": [1]}],
    ids=["minimum", "type", "maximum", "enum"],
)
def test_gate_rejects_a_narrowing_keyword_beside_a_ref(sibling):
    """Invariant (R17): a keyword beside `$ref` applies together with the
    referenced schema (JSON Schema 2020-12), so a narrowing sibling is a
    narrowing, even where the referenced schema has the same keyword (the
    sibling must not be overwritten by the target when dereferencing)."""

    def doc(node):
        return {"type": "object", "properties": {"n": node}, "required": ["n"], "$defs": {"V": _V}}

    old = doc({"$ref": "#/$defs/V"})
    new = doc({"$ref": "#/$defs/V", **sibling})
    assert check_compatible(old, old, old, old, "t", output=True) == []
    for output in (True, False):
        assert check_compatible(old, new, old, new, "t", output=output), (sibling, output)


def test_an_annotation_beside_a_ref_is_not_a_change():
    """A description beside `$ref` (pydantic writes these) changes nothing."""
    old = {"type": "object", "properties": {"n": {"$ref": "#/$defs/V"}}, "$defs": {"V": _V}}
    new = json.loads(json.dumps(old))
    new["properties"]["n"]["description"] = "a count"
    assert check_compatible(old, new, old, new, "t", output=True) == []
