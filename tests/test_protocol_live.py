"""
Live protocol-path tests against a real upstream Datasette (read-only).

Gated by ``@pytest.mark.live`` + ``ZEEKER_LIVE=1`` (auto-skip hook in
tests/conftest.py). Companion to tests/test_protocol_versions.py: the offline
suite locks negotiation/discover/tools-list behavior; these tests additionally
drive ONE representative ``tools/call`` end-to-end through the real mounted
HTTP entry point (ASGI + FastMCP session manager + middleware + upstream
Datasette) on each entry path:

- 2026-07-28 modern stateless path: server/discover then tools/call
  (query_table, limit 2) with the per-request ``_meta`` envelope — NO
  initialize, NO session.
- 2025-06-18 legacy handshake path: initialize then tools/call.

Upstream contract (read-only, tiny limits): query_table on
``pdpc/enforcement_decisions`` with ``limit=2``. Shape-only assertions per the
live-test invariant (08-PATTERNS.md) — no literal content assertions.

Canonical run command (against the local internal upstream)::

    FTS_WARMER_ENABLED=0 UPSTREAM_URL=http://127.0.0.1:8001 \\
    ZEEKER_LIVE=1 uv run pytest -m live -p no:xdist tests/test_protocol_live.py -v

``FTS_WARMER_ENABLED=0`` keeps the startup FTS warm pass out of the run so the
only upstream traffic is the tests' own read-only calls (the warmer is not
part of the protocol surface under test). Run with ``-p no:xdist`` per
08-RESEARCH.md Pitfall 3.
"""

from __future__ import annotations

import json

import httpx
import pytest

from tests.test_protocol_versions import (
    MODERN_VERSION,
    _accept_headers,
    _initialize_body,
    _modern_meta,
    _parse_response,
    _post_modern,
)

# Read-only representative call — 2 rows max (upstream politeness contract).
QUERY_TABLE_ARGS = {"database": "pdpc", "table": "enforcement_decisions", "limit": 2}


def _tools_call_body(call_id: int) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": call_id,
        "method": "tools/call",
        "params": {"name": "query_table", "arguments": QUERY_TABLE_ARGS},
    }


def _assert_envelope_shape(msg: dict) -> dict:
    """Shape-only assertions on a successful query_table envelope (no content)."""
    assert "result" in msg, f"tools/call errored: {msg.get('error')}"
    result = msg["result"]
    assert not result.get("isError"), f"tools/call returned isError: {result}"
    text = next((c["text"] for c in result["content"] if c.get("type") == "text"), None)
    assert text, "tools/call result carried no text content"
    envelope = json.loads(text)
    assert isinstance(envelope.get("data"), list), "envelope.data must be a list"
    assert len(envelope["data"]) <= QUERY_TABLE_ARGS["limit"]
    provenance = envelope.get("provenance") or {}
    assert provenance.get("retrieved_at"), "envelope.provenance.retrieved_at missing"
    assert provenance.get("database") == "pdpc"
    assert provenance.get("table") == "enforcement_decisions"
    return envelope


@pytest.mark.live
def test_live_modern_path_discover_then_query_table(live_server):
    """2026-07-28 end-to-end: server/discover, then a real tools/call with
    NO initialize and NO Mcp-Session-Id (stateless by construction)."""
    discover = {
        "jsonrpc": "2.0",
        "id": 301,
        "method": "server/discover",
        "params": {"_meta": _modern_meta()},
    }
    resp = _post_modern(live_server, discover)
    assert resp.status_code == 200
    msg = _parse_response(resp)
    assert msg is not None and "result" in msg, (
        f"server/discover errored: {(msg or {}).get('error')}"
    )
    assert msg["result"]["supportedVersions"] == [MODERN_VERSION]

    call = {
        "jsonrpc": "2.0",
        "id": 302,
        "method": "tools/call",
        "params": {
            "name": "query_table",
            "arguments": QUERY_TABLE_ARGS,
            "_meta": _modern_meta(),
        },
    }
    resp = _post_modern(live_server, call, mcp_name="query_table")
    assert resp.status_code == 200
    assert "mcp-session-id" not in resp.headers
    call_msg = _parse_response(resp)
    assert call_msg is not None
    _assert_envelope_shape(call_msg)


@pytest.mark.live
def test_live_legacy_handshake_then_query_table(live_server):
    """2025-06-18 end-to-end: initialize handshake, then a real tools/call."""
    resp = httpx.post(
        live_server, json=_initialize_body("2025-06-18"), headers=_accept_headers(), timeout=30.0
    )
    assert resp.status_code == 200
    msg = _parse_response(resp)
    assert msg is not None and "result" in msg, f"initialize errored: {(msg or {}).get('error')}"
    assert msg["result"]["protocolVersion"] == "2025-06-18"

    resp = httpx.post(
        live_server, json=_tools_call_body(303), headers=_accept_headers(), timeout=30.0
    )
    assert resp.status_code == 200
    assert "mcp-session-id" not in resp.headers
    call_msg = _parse_response(resp)
    assert call_msg is not None
    _assert_envelope_shape(call_msg)
