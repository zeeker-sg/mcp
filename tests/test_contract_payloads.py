"""Frozen legacy wire payloads (structured content + text block) and error shapes.

Today's output for legacy-shaped calls must be byte-identical to the goldens under
tests/fixtures/contract/legacy_3171d2f/ (retrieved_at frozen, offline ranking mode =
SEARCH_RANKING "legacy"). Intentional corrections go through expected_corrections.json
(see tests/fixtures/contract/README.md); the goldens themselves are never edited.
"""

from __future__ import annotations

import json

import pytest

from tests.perf import contract
from tests.perf.contract import expected_golden, golden_is_corrected, normalise_record
from tests.perf.harness import (
    CONTRACT_DIR,
    ERROR_SCENARIOS,
    SCENARIOS,
    dump_json,
    freeze_retrieved_at,
    legacy_env,
    run_calls,
)


@pytest.fixture(autouse=True)
def _frozen(monkeypatch):
    freeze_retrieved_at(monkeypatch)


def _assert_matches(rel: str, actual) -> None:
    expected = expected_golden(rel)
    assert actual == expected, f"{rel}: wire payload drifted from the frozen legacy golden"
    if not golden_is_corrected(rel):
        # byte-identical, not merely equal
        assert dump_json(actual) == (CONTRACT_DIR / rel).read_text()


def test_search_goldens_were_captured_in_legacy_ranking_mode():
    """The suite's offline default has no upstream token, hence SEARCH_RANKING == 'legacy'."""
    from mcp_zeeker import config

    assert config.SEARCH_RANKING == "legacy"


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
async def test_legacy_payload_is_byte_identical(scenario):
    async with legacy_env(failures=scenario.failures) as env:
        recs = await run_calls(env.client, scenario.calls)
    _assert_matches(f"payloads/{scenario.name}.json", [normalise_record(r) for r in recs])


def test_structured_and_text_representations_agree():
    """COMPAT-1: both representations are frozen, and the text block mirrors the structure."""
    for sc in SCENARIOS:
        for rec in json.loads((CONTRACT_DIR / f"payloads/{sc.name}.json").read_text()):
            assert rec["is_error"] is False
            assert len(rec["text_blocks"]) == 1
            assert json.loads(rec["text_blocks"][0]) == rec["structured_content"]


@pytest.mark.parametrize("entry", ERROR_SCENARIOS, ids=lambda e: e[1])
async def test_legacy_error_wire_shape(entry):
    code, label, scenario = entry
    async with legacy_env(failures=scenario.failures) as env:
        recs = await run_calls(env.client, scenario.calls)
    _assert_matches(
        f"errors/{label}.json",
        {"catalog_code": code, "calls": [normalise_record(r) for r in recs]},
    )


async def test_legacy_rate_limited_wire_shape():
    _assert_matches("errors/rate_limited.json", await contract.capture_rate_limited())


def test_error_goldens_surface_as_tool_errors_with_catalog_prefix():
    """How each code reaches an MCP client: is_error with one text block 'code: message'."""
    for code, label, _ in ERROR_SCENARIOS:
        # Corrected goldens (expected_corrections.json) — PR 12 catalogued the
        # list_tables upstream failure, which the raw 3171d2f golden left uncatalogued.
        gold = expected_golden(f"errors/{label}.json")
        rec = gold["calls"][-1]
        assert rec["is_error"] is True and rec["structured_content"] is None
        if code != "(uncatalogued)":
            assert rec["text_blocks"][0].startswith(f"{code}: "), (label, rec["text_blocks"])


def test_catalog_coverage_and_known_unreachable_codes():
    """Every docs/errors.md code is golden-covered or listed here as unreachable offline."""
    import re
    from pathlib import Path

    docs = Path(__file__).resolve().parent.parent / "docs" / "errors.md"
    catalog = set(re.findall(r"^\| `([a-z_]+)` \|", docs.read_text(), re.M))
    assert len(catalog) == 11
    covered = {c for c, _, _ in ERROR_SCENARIOS} | {"rate_limited"}
    # query_timeout: no tool emits it at 3171d2f. discovery maps timeouts into
    # upstream_unavailable ("timed out"), query_table maps them to upstream_unavailable,
    # list_tables lets the raw upstream exception through. Frozen as-is; see README.
    unreachable = {"query_timeout"}
    assert catalog - covered == unreachable


def test_corrections_file_is_well_formed():
    for corr in contract.load_corrections():
        assert {"file", "pointer", "op", "reason", "pr"} <= set(corr)
        assert corr["reason"].strip() and corr["pr"].strip()
        assert (CONTRACT_DIR / corr["file"]).exists(), corr["file"]
        expected_golden(corr["file"])  # pointer must resolve


def test_correction_mechanism_applies_and_rejects_unresolvable_pointers():
    doc = {"a": [{"b": 1, "c": 2}]}
    out = contract.apply_pointer_op(doc, {"pointer": "/a/0/b", "op": "replace", "value": 9})
    assert out == {"a": [{"b": 9, "c": 2}]} and doc["a"][0]["b"] == 1
    assert contract.apply_pointer_op(doc, {"pointer": "/a/0/c", "op": "remove"}) == {
        "a": [{"b": 1}]
    }
    assert (
        contract.apply_pointer_op(doc, {"pointer": "/a/0/d", "op": "add", "value": 3})["a"][0]["d"]
        == 3
    )
    with pytest.raises((KeyError, IndexError, AssertionError)):
        contract.apply_pointer_op(doc, {"pointer": "/a/5/b", "op": "replace", "value": 1})
