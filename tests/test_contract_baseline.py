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
