"""SAFE-1 — docs/errors.md matches the code: the documented codes are exactly the
11 in CATALOG, every code a source literal can emit is documented, and the stale
statements fixed in PR 12 stay fixed."""

from __future__ import annotations

import json
import re
from pathlib import Path

from mcp_zeeker import config
from mcp_zeeker.core.errors import CATALOG
from mcp_zeeker.core.middleware import error_enrichment as ee
from mcp_zeeker.core.middleware import protocol_errors as pe

ROOT = Path(__file__).resolve().parent.parent
DOC = (ROOT / "docs" / "errors.md").read_text()
SRC = ROOT / "src" / "mcp_zeeker"


def _documented_codes() -> set[str]:
    return set(re.findall(r"^\| `([a-z_]+)` \|", DOC, re.M))


def _emitted_codes() -> set[str]:
    """Every `<code>: ` prefix that opens a string literal in the server source."""
    pattern = re.compile(r"""["']([a-z][a-z_]+): """)
    found: set[str] = set()
    for path in SRC.rglob("*.py"):
        for code in pattern.findall(path.read_text()):
            if code in CATALOG:
                found.add(code)
    return found


def test_documented_codes_are_exactly_the_catalog():
    assert _documented_codes() == set(CATALOG)
    assert len(CATALOG) == 11


def test_every_code_the_source_can_emit_is_documented():
    emitted = _emitted_codes() | {"rate_limited"}  # ASGI body, built from a dict
    assert emitted <= _documented_codes()
    assert emitted == set(CATALOG)


def test_database_count_is_current():
    assert len(config.ALLOWED_DATABASES) == 6
    assert "four allowed databases" not in DOC
    assert "six allowed databases" in DOC


def test_rate_limited_body_matches_the_frozen_wire_shape():
    golden = json.loads(
        (ROOT / "tests/fixtures/contract/legacy_3171d2f/errors/rate_limited.json").read_text()
    )
    block = re.search(r"## rate_limited Response Shape.*?```json\n(.*?)```", DOC, re.S)
    assert block, "rate_limited body example missing"
    body = json.loads(block.group(1))
    assert list(body) == ["error"]
    assert list(body["error"]) == ["code", "message", "retry_after_seconds", "request_id"]
    assert set(body["error"]) == set(golden["body"]["error"])
    assert body["error"]["message"] == golden["body"]["error"]["message"]
    assert "Retry-After" in DOC


def test_fixed_literals_are_documented():
    for literal in (
        ee._TOOL_UNKNOWN,
        ee._ARG_UNKNOWN,
        ee._ARG_MISSING,
        ee._ARG_INVALID,
        ee._FILTER_OP_INVALID,
        ee._CURSOR_INVALID,
        ee._UPSTREAM_FAILED,
        ee._TOOL_FAILED,
        ee._RESOURCE_UNKNOWN,
        ee._RESOURCE_FAILED,
        "unknown_database: Database not found",
        "unknown_table: Table not found",
        "unknown_column: Column not found",
        pe.METHOD_NOT_FOUND_MESSAGE,
        pe.PARSE_ERROR_MESSAGE,
        pe.INVALID_MESSAGE,
    ):
        assert f"`{literal}" in DOC, literal


def _source_literals() -> set[str]:
    """Every string constant in the server source that opens with a catalogue
    code (for an f-string, its fixed leading part)."""
    import ast

    found: set[str] = set()
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                code, sep, _ = node.value.partition(": ")
                if sep and code in CATALOG and node.value[len(code) + 2 :][:1].isalpha():
                    found.add(node.value)
    return found


def test_every_source_literal_is_documented_once():
    """The merged catalogue lists every literal the code can emit, once."""
    flat = " ".join(DOC.split())
    for literal in sorted(_source_literals()):
        text = " ".join(literal.split()).rstrip()
        assert flat.count(f"`{text}") == 1, literal


def test_success_payload_promise_names_the_migration_corrections():
    """COMPAT-1 allows migration-noted corrections; the doc must not promise
    "no new nulls" without pointing at them (newsroom licence and summary)."""
    flat = " ".join(DOC.split())
    assert "except the corrections in the CHANGELOG migration notes" in flat
