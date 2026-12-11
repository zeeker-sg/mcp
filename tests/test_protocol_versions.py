"""
Protocol-version regression tests — lock the 2026-07-28 verification results
on the fastmcp 4.2.6 / mcp SDK 2.3.0 / starlette 1.10.0 stack.

Verification run (2026-12-10, branch feature/protocol-2026-07-28-verification)
measured against the real mounted HTTP entry point (uvicorn, stateless mount):

- 2026-07-28 (modern stateless path): a `MCP-Protocol-Version: 2026-07-28`
  header routes the request to the SDK's per-request-envelope handler. The
  body's `params._meta` MUST carry `io.modelcontextprotocol/protocolVersion`
  and `io.modelcontextprotocol/clientCapabilities` (clientInfo SHOULD);
  `Mcp-Method` must mirror the body method. `server/discover` returns HTTP 200
  with `supportedVersions: ["2026-07-28"]` and `serverInfo` stamped into
  `result._meta["io.modelcontextprotocol/serverInfo"]` (name "zeeker").
  A discover without the `_meta` envelope is rejected with HTTP 400 +
  JSON-RPC -32602 naming the missing keys. `initialize` is NOT the entry
  for this version: it clamps down to 2025-11-25 (latest handshake version).
- 2025-11-25 / 2025-06-18 (legacy handshake path): `initialize` negotiates
  exactly the requested version and returns top-level `serverInfo` with
  name "zeeker".
- The tools/list payload (names + input schemas) is byte-identical across
  all three versions, and no `Mcp-Session-Id` header is ever issued
  (stateless_http=True).

These tests need no upstream Datasette access: initialize, server/discover
and tools/list are served from the registered tool table. They use the
`live_server` fixture (random-port uvicorn in a daemon thread) so the real
ASGI + FastMCP session-manager stack runs — same pattern as
tests/test_transport_stateless_session.py.
"""

from __future__ import annotations

import json

import httpx
import pytest
import pytest_httpx

# Reserved `_meta` keys of the 2026-07-28 per-request envelope
# (mcp_types._types, SDK 2.3.0).
PV_META_KEY = "io.modelcontextprotocol/protocolVersion"
CLIENT_INFO_META_KEY = "io.modelcontextprotocol/clientInfo"
CLIENT_CAPABILITIES_META_KEY = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO_META_KEY = "io.modelcontextprotocol/serverInfo"

MODERN_VERSION = "2026-07-28"
# The July-2026 spec revision retires initialize; the SDK serves the
# handshake-era versions through initialize and clamps anything newer to
# the latest handshake version.
LATEST_HANDSHAKE_VERSION = "2025-11-25"
LEGACY_VERSIONS = ("2025-06-18", "2025-11-25")

ACCEPT = "application/json, text/event-stream"

# The six published tools (README "Published tools" table).
PUBLISHED_TOOL_NAMES = {
    "describe_table",
    "fetch",
    "list_databases",
    "list_tables",
    "query_table",
    "search",
}


def _accept_headers() -> dict[str, str]:
    return {"Content-Type": "application/json", "Accept": ACCEPT}


def _modern_meta() -> dict:
    """The per-request `_meta` envelope every 2026-07-28 request must carry."""
    return {
        PV_META_KEY: MODERN_VERSION,
        CLIENT_CAPABILITIES_META_KEY: {},
        CLIENT_INFO_META_KEY: {"name": "protocol-versions-test", "version": "1.0"},
    }


def _initialize_body(protocol_version: str) -> dict:
    """Legacy handshake initialize request for a handshake-era version."""
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": protocol_version,
            "capabilities": {},
            "clientInfo": {"name": "protocol-versions-test", "version": "1.0"},
        },
    }


def _tools_list_body() -> dict:
    return {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}


def _parse_response(resp: httpx.Response) -> dict | None:
    """Parse a JSON or SSE-framed JSON-RPC response into its first message.

    The modern 2026-07-28 path answers application/json; the legacy path
    answers text/event-stream (one `data:` line per JSON-RPC message).
    """
    ct = resp.headers.get("content-type", "")
    if "text/event-stream" in ct:
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                payload = line[len("data:") :].strip()
                if payload:
                    try:
                        return json.loads(payload)
                    except json.JSONDecodeError:
                        continue
        return None
    try:
        return json.loads(resp.text)
    except json.JSONDecodeError:
        return None


def _post(server: str, body: dict, headers: dict | None = None) -> httpx.Response:
    return httpx.post(server, json=body, headers=headers or _accept_headers(), timeout=30.0)


def _post_modern(server: str, body: dict, mcp_name: str | None = None) -> httpx.Response:
    """POST a 2026-07-28 request with the required routing headers.

    `Mcp-Method` must mirror the body method; name-bearing methods
    (tools/call → "name") must also mirror the named parameter in `Mcp-Name`.
    """
    headers = {
        "MCP-Protocol-Version": MODERN_VERSION,
        "Mcp-Method": body["method"],
    }
    if mcp_name is not None:
        headers["Mcp-Name"] = mcp_name
    return _post(server, body, headers)


def _tool_identity(msg: dict | None) -> tuple[frozenset, str]:
    """(tool names, sorted-schema digest) of a tools/list result message."""
    assert msg is not None, "tools/list response did not parse into a JSON-RPC message"
    assert "result" in msg, f"tools/list returned a JSON-RPC error: {msg.get('error')}"
    tools = msg["result"]["tools"]
    names = frozenset(t["name"] for t in tools)
    schemas = {t["name"]: json.dumps(t.get("inputSchema", {}), sort_keys=True) for t in tools}
    digest = json.dumps({n: schemas[n] for n in sorted(schemas)}, sort_keys=True)
    return names, digest


# ---------------------------------------------------------------------------
# Legacy handshake path: per-version negotiation results
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("version", LEGACY_VERSIONS)
def test_initialize_negotiates_exactly_the_requested_legacy_version(live_server, version):
    """Lock (i): initialize on a handshake-era version negotiates it verbatim.

    2025-11-25 → negotiated 2025-11-25; 2025-06-18 → negotiated 2025-06-18
    (verified against the running server; matches PROD's measured behavior).
    Also locks (iv): serverInfo.name == "zeeker" on the handshake result, and
    the stateless invariant: no Mcp-Session-Id header is issued.
    """
    resp = _post(live_server, _initialize_body(version))
    assert resp.status_code == 200
    assert "mcp-session-id" not in resp.headers, "stateless mount must not issue Mcp-Session-Id"
    msg = _parse_response(resp)
    assert msg is not None and "result" in msg, f"initialize errored: {(msg or {}).get('error')}"
    assert msg["result"]["protocolVersion"] == version
    assert msg["result"]["serverInfo"]["name"] == "zeeker"
    assert msg["result"]["serverInfo"]["version"] == "0.1.0"


def test_initialize_with_modern_version_clamps_to_latest_handshake(live_server):
    """initialize is the HANDSHAKE-era entry: a 2026-07-28 version inside it
    is not a handshake version, so the SDK clamps down to 2025-11-25
    (LATEST_HANDSHAKE_VERSION). 2026-07-28 clients must enter via
    server/discover instead (next test)."""
    resp = _post(live_server, _initialize_body(MODERN_VERSION))
    assert resp.status_code == 200
    msg = _parse_response(resp)
    assert msg is not None and "result" in msg, f"initialize errored: {(msg or {}).get('error')}"
    assert msg["result"]["protocolVersion"] == LATEST_HANDSHAKE_VERSION
    assert msg["result"]["serverInfo"]["name"] == "zeeker"


# ---------------------------------------------------------------------------
# Modern stateless path: server/discover on 2026-07-28
# ---------------------------------------------------------------------------


def test_server_discover_modern_path(live_server):
    """Lock (ii): server/discover on the 2026-07-28 stateless path.

    Entry shape (July 2026 spec, SDK 2.3.0 classify_inbound_request):
    `MCP-Protocol-Version: 2026-07-28` header + `params._meta` envelope +
    `Mcp-Method: server/discover`. No initialize, no session. The result
    advertises supportedVersions == ["2026-07-28"] and carries serverInfo
    (name "zeeker") in `result._meta` — this failed with -32602 on the old
    fastmcp 3.4.7 stack, so this test pins the 4.2.6 behavior.
    """
    body = {
        "jsonrpc": "2.0",
        "id": 101,
        "method": "server/discover",
        "params": {"_meta": _modern_meta()},
    }
    resp = _post_modern(live_server, body)
    assert resp.status_code == 200
    assert "mcp-session-id" not in resp.headers
    msg = _parse_response(resp)
    assert msg is not None and "result" in msg, (
        f"server/discover errored: {(msg or {}).get('error')}"
    )
    result = msg["result"]
    assert result["supportedVersions"] == [MODERN_VERSION]
    assert "capabilities" in result
    # serverInfo travels in result._meta on the modern path (spec #3002).
    server_info = result["_meta"][SERVER_INFO_META_KEY]
    assert server_info["name"] == "zeeker"
    assert server_info["version"] == "0.1.0"


def test_server_discover_without_meta_envelope_is_rejected(live_server):
    """The `_meta` envelope is REQUIRED on every 2026-07-28 request: without
    it the classifier rejects with HTTP 400 + JSON-RPC -32602 naming the two
    required keys (structured rejection, not a generic parse error)."""
    body = {"jsonrpc": "2.0", "id": 102, "method": "server/discover", "params": {}}
    resp = _post_modern(live_server, body)
    assert resp.status_code == 400
    msg = _parse_response(resp)
    assert msg is not None and "error" in msg
    assert msg["error"]["code"] == -32602
    assert PV_META_KEY in msg["error"]["message"]
    assert CLIENT_CAPABILITIES_META_KEY in msg["error"]["message"]


def test_modern_tools_list_without_initialize_or_session(live_server):
    """Stateless mount invariant: a 2026-07-28 tools/list — with NO prior
    initialize and NO Mcp-Session-Id header — succeeds and returns the full
    published tool set."""
    body = {
        "jsonrpc": "2.0",
        "id": 103,
        "method": "tools/list",
        "params": {"_meta": _modern_meta()},
    }
    resp = _post_modern(live_server, body)
    assert resp.status_code == 200
    assert "mcp-session-id" not in resp.headers
    names, _ = _tool_identity(_parse_response(resp))
    assert names == PUBLISHED_TOOL_NAMES


# ---------------------------------------------------------------------------
# Tools identical across all three protocol versions
# ---------------------------------------------------------------------------


def test_tools_identical_across_protocol_versions(live_server):
    """Lock (iii): the tools/list payload (names + input schemas) is
    identical across the 2026-07-28 modern path and both legacy handshake
    versions. Compares sorted name sets and a sorted-JSON digest of every
    tool's inputSchema."""
    identities: dict[str, tuple[frozenset, str]] = {}

    # 2026-07-28: no initialize, modern envelope.
    body = {
        "jsonrpc": "2.0",
        "id": 201,
        "method": "tools/list",
        "params": {"_meta": _modern_meta()},
    }
    resp = _post_modern(live_server, body)
    assert resp.status_code == 200
    identities[MODERN_VERSION] = _tool_identity(_parse_response(resp))

    # Legacy: initialize first (handshake clients), then tools/list.
    for version in LEGACY_VERSIONS:
        init_resp = _post(live_server, _initialize_body(version))
        assert init_resp.status_code == 200
        assert "mcp-session-id" not in init_resp.headers
        list_resp = _post(live_server, _tools_list_body())
        assert list_resp.status_code == 200
        assert "mcp-session-id" not in list_resp.headers
        identities[version] = _tool_identity(_parse_response(list_resp))

    modern_identity = identities[MODERN_VERSION]
    for version in LEGACY_VERSIONS:
        assert identities[version] == modern_identity, (
            f"tools/list differs between {MODERN_VERSION} and {version}: "
            f"{identities[version]!r} vs {modern_identity!r}"
        )
    # The identical set is exactly the published six-tool contract.
    assert modern_identity[0] == PUBLISHED_TOOL_NAMES


# ---------------------------------------------------------------------------
# Corrected status surfaces
# ---------------------------------------------------------------------------


async def test_mcp_get_status_body_advertises_proven_protocol(asgi_client):
    """Lock (v): GET /mcp/ returns the lightweight status JSON advertising
    the protocol the server actually serves on this stack.

    Before the 2026-07-28-verification fix this endpoint 405'd on
    starlette 1.10.0 (Mount stopped rewriting scope["path"], so the GET
    interception never fired) and, when it did answer on the old stack, it
    advertised the stale "2025-06-18" claim with a FastMCP-3.4.x comment.
    """
    resp = await asgi_client.get("/mcp/")
    assert resp.status_code == 200
    assert resp.json() == {
        "status": "ok",
        "protocol": "2026-07-28",
        "name": "zeeker",
        "stateless": True,
    }


async def test_healthz_body_unchanged(asgi_client, httpx_mock: pytest_httpx.HTTPXMock):
    """Lock (v): /healthz remains liveness-only — {"status": "ok"} — and
    dispatches no upstream request (OBS-01; belt-and-suspenders mirror of
    tests/test_app.py against the current pins)."""
    resp = await asgi_client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    assert httpx_mock.get_requests() == []
