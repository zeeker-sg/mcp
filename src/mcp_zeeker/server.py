# src/mcp_zeeker/server.py
# Source: 01-PATTERNS.md "src/mcp_zeeker/server.py" section
from __future__ import annotations

from fastmcp import FastMCP

from mcp_zeeker.core.middleware.access_log import StructuredLogMiddleware
from mcp_zeeker.core.middleware.deadline import DeadlineMiddleware
from mcp_zeeker.core.middleware.error_enrichment import ErrorEnrichmentMiddleware
from mcp_zeeker.core.middleware.protocol_errors import MethodNotFoundRedaction
from mcp_zeeker.core.middleware.retrieved_at import RetrievedAtMiddleware
from mcp_zeeker.core.middleware.session_log import SessionLogMiddleware
from mcp_zeeker.core.middleware.upstream_class import UpstreamClassMiddleware

mcp = FastMCP(name="zeeker", version="0.1.0")
# MUST be the FIRST mcp.add_middleware() call — Phase 6 D6-09 / D6-10 /
# Pitfall 4. FastMCP middleware executes FIFO ("first added is first in,
# last out"). Placing RetrievedAtMiddleware first guarantees the
# tool_started_at contextvar is bound on every call that reaches the
# handler, even after Phase 7 adds rate-limit middleware that may raise
# ToolError before call_next.
mcp.add_middleware(RetrievedAtMiddleware())
# ERR-03: append [request_id: ...] to ToolError messages — registered AFTER
# RetrievedAt so retrieved_at stays bound during error handling.
mcp.add_middleware(ErrorEnrichmentMiddleware())
mcp.add_middleware(StructuredLogMiddleware())
# Emits `session_start` on MCP `initialize` (legacy clients, #5) and
# `first_request` on the first non-initialize request (new-spec clients
# that skip the handshake per the July 2026 spec revision).
# request_id/ip_prefix are bound at the ASGI layer, so ordering among these
# does not affect their availability in the log line.
mcp.add_middleware(SessionLogMiddleware())
# PERF-1: the one end-to-end request deadline. Beneath ErrorEnrichment (its
# catalogued expiry error gets the request ID) and beneath the access log
# (the `tool_call` line records the expiry); above UpstreamClass, so the
# deadline covers everything the handler does.
mcp.add_middleware(DeadlineMiddleware())
# PERF-1: innermost — sets the upstream work class (direct / search) for the
# tool handler and emits `upstream_admission` only when this call queued.
mcp.add_middleware(UpstreamClassMiddleware())
# SAFE-1: MCP SDK-level middleware (runs below FastMCP, around method lookup):
# "Method not found" must not echo the requested method name in `data`.
# `_mcp_server` is FastMCP's low-level server; tests/test_protocol_surfaces.py
# pins that this hook is installed and effective.
mcp._mcp_server.middleware.append(MethodNotFoundRedaction())

# Tool modules register themselves on import via @mcp.tool decorator.
# These imports MUST run before mcp.http_app() is called.
# Plan 04 overwrites the placeholder tool files with real implementations.
from mcp_zeeker import prompts  # noqa: F401, E402
from mcp_zeeker.tools import discovery, retrieval, search  # noqa: F401, E402
