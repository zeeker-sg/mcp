"""Backward-compatibility of tool/prompt definitions vs the frozen legacy baseline (3171d2f).

This is NOT an equality check. Later PRs may add optional arguments (collections,
include_coverage, view, q, cursor, ...) and optional output properties; they may not
break anything a legacy client relied on. Fixtures: tests/fixtures/contract/legacy_3171d2f.
"""

from __future__ import annotations

import json

import pytest

from mcp_zeeker import config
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
