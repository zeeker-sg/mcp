"""
SAFE-1 — the error catch-all's contract with layers beneath it, and pins for the
protocol-surface hooks.

Contract (shared with the per-call deadline / cancel-and-drain work):

* the catch-all catches ``Exception`` only: ``asyncio.CancelledError`` (anyio's
  cancellation on the asyncio backend) and other ``BaseException`` propagate, so
  limiter slots and admission permits drain;
* a ``ToolError`` already carrying one of the 11 catalogue prefixes passes through
  unchanged apart from the ``[request_id: …]`` suffix;
* a bare ``TimeoutError`` is NOT mapped to a code (timeouts belong to the deadline
  layer); it is rendered with the generic fixed literal.
"""

from __future__ import annotations

import asyncio

import mcp_types as mt
import pytest
import structlog
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import MiddlewareContext

from mcp_zeeker.core.errors import CATALOG, TOOL_NAMES
from mcp_zeeker.core.middleware.error_enrichment import ErrorEnrichmentMiddleware
from mcp_zeeker.core.middleware.protocol_errors import MethodNotFoundRedaction
from mcp_zeeker.server import mcp


def _ctx(name: str = "query_table") -> MiddlewareContext:
    return MiddlewareContext(
        message=mt.CallToolRequestParams(name=name, arguments={}),
        method="tools/call",
    )


def _raising(exc: BaseException):
    async def call_next(_ctx):
        raise exc

    return call_next


@pytest.fixture
def bound_request_id():
    structlog.contextvars.bind_contextvars(request_id="feedc0de")
    yield "feedc0de"
    structlog.contextvars.unbind_contextvars("request_id")


@pytest.mark.parametrize(
    "exc",
    [asyncio.CancelledError(), KeyboardInterrupt(), SystemExit(1)],
    ids=["CancelledError", "KeyboardInterrupt", "SystemExit"],
)
async def test_catch_all_never_swallows_cancellation_or_base_exceptions(exc):
    with pytest.raises(type(exc)):
        await ErrorEnrichmentMiddleware().on_call_tool(_ctx(), _raising(exc))


async def test_every_registered_tool_middleware_propagates_cancellation():
    """Whole registered FastMCP chain, not just the catch-all."""
    for mw in mcp.middleware:
        with pytest.raises(asyncio.CancelledError):
            await mw.on_call_tool(_ctx(), _raising(asyncio.CancelledError()))


async def test_cancelled_tool_call_is_not_rendered_as_an_error_result():
    """A handler cancelled mid-flight (deadline cancel-and-drain) surfaces as
    cancellation to the awaiting caller, never as an is_error tool result."""
    server = FastMCP("cancel-probe")
    server.add_middleware(ErrorEnrichmentMiddleware())
    started = asyncio.Event()

    @server.tool
    async def slow() -> str:
        started.set()
        await asyncio.sleep(30)
        return "never"

    async with Client(server) as client:
        # server-side call through the full middleware chain
        task = asyncio.create_task(server.call_tool("slow", {}))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # the server is still healthy afterwards
        assert {t.name for t in await client.list_tools()} == {"slow"}


@pytest.mark.parametrize("code", [c for c in CATALOG if c != "rate_limited"])
async def test_catalogued_tool_error_from_a_lower_layer_passes_through(code, bound_request_id):
    message = f"{code}: synthetic message from a lower layer"
    with pytest.raises(ToolError) as info:
        await ErrorEnrichmentMiddleware().on_call_tool(_ctx(), _raising(ToolError(message)))
    assert str(info.value) == f"{message} [request_id: {bound_request_id}]"


async def test_synthetic_query_timeout_from_a_handler_end_to_end(bound_request_id):
    server = FastMCP("timeout-probe")
    server.add_middleware(ErrorEnrichmentMiddleware())

    @server.tool
    async def deadline() -> str:
        raise ToolError("query_timeout: Query timed out")

    async with Client(server) as client:
        res = await client.call_tool("deadline", {}, raise_on_error=False)
    assert res.is_error
    text = res.content[0].text
    assert text.startswith("query_timeout: Query timed out")
    assert text in (
        "query_timeout: Query timed out",
        f"query_timeout: Query timed out [request_id: {bound_request_id}]",
    )


@pytest.mark.parametrize("exc", [TimeoutError(), TimeoutError()])
async def test_bare_timeout_is_not_mapped_to_a_code(exc, bound_request_id):
    with pytest.raises(ToolError) as info:
        await ErrorEnrichmentMiddleware().on_call_tool(_ctx(), _raising(exc))
    assert str(info.value) == f"Tool call failed [request_id: {bound_request_id}]"


def test_registered_middleware_order_is_pinned():
    """Outermost → innermost, as registered in server.py (reported to the integrator)."""
    assert [type(m).__name__ for m in mcp.middleware] == [
        "DereferenceRefsMiddleware",  # FastMCP built-in, registered by the framework
        "RetrievedAtMiddleware",
        "ErrorEnrichmentMiddleware",
        "StructuredLogMiddleware",
        "SessionLogMiddleware",
        # PERF-1: beneath ErrorEnrichment, so a deadline expiry (a catalogued
        # ToolError) gets its request ID from the enrichment above it.
        "DeadlineMiddleware",
        "UpstreamClassMiddleware",
    ]


def test_method_not_found_redaction_is_installed():
    assert any(isinstance(m, MethodNotFoundRedaction) for m in mcp._mcp_server.middleware)


def test_transport_error_redaction_wraps_the_production_mcp_mount():
    """The ASGI tests (tests/_served_app.py) re-wrap a fresh MCP app themselves,
    so they cannot see the production wiring: pin it here."""
    from mcp_zeeker import app as appmod
    from mcp_zeeker.core.middleware.protocol_errors import TransportErrorRedactionMiddleware

    assert isinstance(appmod._mcp_asgi, TransportErrorRedactionMiddleware)
    assert appmod._mcp_asgi.app is appmod.mcp_app


async def test_tool_names_constant_matches_registered_tools():
    async with Client(mcp) as client:
        assert {t.name for t in await client.list_tools()} == set(TOOL_NAMES)
