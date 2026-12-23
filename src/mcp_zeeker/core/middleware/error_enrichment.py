"""
ErrorEnrichmentMiddleware — append `[request_id: <hex>]` to every ToolError
message so an MCP client and a server-side log line can be correlated by a
single hex token (ERR-03).

Why this lives at the FastMCP middleware layer (not ASGI):
    `request_id` is bound to the structlog contextvar by
    `core/middleware/request_id.py:RequestIdMiddleware` (ASGI layer, outermost).
    By the time `on_call_tool` runs the contextvar is already bound, so this
    middleware reads it passively via `structlog.contextvars.get_contextvars()`
    — no contextvar token set/reset is needed.

Code-prefix preservation:
    The catalog code is the substring BEFORE the first `: ` in the ToolError
    message. This middleware appends ` [request_id: <hex>]` to the END of the
    message, so the prefix-based catalog detector (used by
    `tests/test_error_catalog.py::test_all_errors_have_stable_code`) keeps
    working unchanged. Example transformation:
        before: "unknown_database: Database not found: foo"
        after:  "unknown_database: Database not found: foo [request_id: abc123]"

Middleware ordering:
    Registered AFTER `RetrievedAtMiddleware` in `server.py`. FastMCP middleware
    is FIFO ("first added is first in, last out"), so RetrievedAt's
    `tool_started_at` contextvar remains BOUND while ErrorEnrichment runs the
    `try/except`. This preserves D6-09 / D6-10 ordering and the F-7-3 ordering
    note in 07-CONTEXT.md (RequestId at ASGI → OriginAllowlist at ASGI →
    RateLimit at ASGI → FastMCP RetrievedAt → FastMCP ErrorEnrichment → handler).

Scope:
    Only `ToolError` is intercepted. Generic `Exception` is NOT caught — Phase 7
    ERR-03 is about correlating structured-error responses with log lines, not
    about silencing every unexpected crash. Non-ToolError exceptions still
    propagate to FastMCP's default error handling.

INJ-05 carry-forward:
    The `request_id` contextvar value is an opaque hex string set by
    `RequestIdMiddleware` (a uuid4 hex unless the client supplies a value
    matching `_REQUEST_ID_PATTERN = ^[A-Za-z0-9_\\-]{1,128}$`). It cannot be
    used to smuggle user content into the error message — the regex bounds
    the character set and length.
"""

from __future__ import annotations

import structlog
from fastmcp.exceptions import DisabledError, FastMCPError, NotFoundError, ToolError
from fastmcp.exceptions import ValidationError as FastMCPValidationError
from fastmcp.server.middleware import Middleware, MiddlewareContext
from mcp import MCPError
from mcp_types import INTERNAL_ERROR, INVALID_PARAMS
from pydantic import ValidationError as PydanticValidationError
from structlog.contextvars import get_contextvars

logger = structlog.get_logger()

# Fixed prompt-path error literals (PROMPT-1 / SAFE-1). The catalog code is the
# prefix before the first ": ", exactly as for ToolError. These strings never
# interpolate the prompt name, an argument, the rendered text or the exception:
# all of those are caller-supplied or contain the caller's query. The renderer
# failure has no catalog code of its own (the catalog is locked at 11 codes), so
# it carries no prefix.
_PROMPT_UNKNOWN = "invalid_query: Unknown prompt"
_PROMPT_BAD_ARGUMENTS = "invalid_query: Missing or invalid prompt arguments"
_PROMPT_RENDER_FAILED = "Prompt could not be rendered"


def _safe_prompt_error(message: str, code: int) -> MCPError:
    """Build an MCPError carrying only a fixed literal plus the opaque request_id."""
    request_id = get_contextvars().get("request_id", "")
    if request_id:
        message = f"{message} [request_id: {request_id}]"
    return MCPError(code=code, message=message)


def _is_bad_arguments(exc: BaseException) -> bool:
    """True when the failure is argument validation, not a handler fault."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        if isinstance(cur, (FastMCPValidationError, PydanticValidationError)):
            return True
        seen.add(id(cur))
        cur = cur.__cause__ or cur.__context__
    return False


class ErrorEnrichmentMiddleware(Middleware):
    """Append `[request_id: <hex>]` to every ToolError message (ERR-03).

    See module docstring for ordering, code-prefix preservation, and INJ-05
    properties.
    """

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        try:
            return await call_next(context)
        except ToolError as exc:
            request_id = get_contextvars().get("request_id", "")
            if not request_id:
                # Test path or any path that bypassed RequestIdMiddleware:
                # re-raise the original unmodified so the catalog code prefix
                # stays exactly as the handler emitted it.
                raise
            # FastMCP's ToolError exposes its message via str() / args[0] —
            # there is no `.message` attribute on the public API. Use str(exc)
            # to obtain the human-readable message string.
            new_message = f"{exc!s} [request_id: {request_id}]"
            raise ToolError(new_message) from exc

    async def on_get_prompt(self, context: MiddlewareContext, call_next):
        """Render prompt failures as fixed safe messages (PROMPT-1).

        Whatever the renderer or FastMCP raised (unknown name, missing or
        wrong-type argument, a handler exception) is replaced by a fixed literal
        plus the request_id. The original exception is NOT chained (`from None`)
        so no traceback carrying the query or rendered text can reach a client
        or a serializer that walks `__cause__`.
        """
        try:
            return await call_next(context)
        except (NotFoundError, DisabledError):
            raise _safe_prompt_error(_PROMPT_UNKNOWN, INVALID_PARAMS) from None
        except MCPError as exc:
            # Already a wire error (e.g. from a nested layer): keep its code but
            # never its message, which may name the prompt or echo input.
            code = exc.error.code
            if code == INVALID_PARAMS:
                raise _safe_prompt_error(_PROMPT_BAD_ARGUMENTS, INVALID_PARAMS) from None
            raise _safe_prompt_error(_PROMPT_RENDER_FAILED, INTERNAL_ERROR) from None
        except FastMCPError as exc:
            if _is_bad_arguments(exc):
                raise _safe_prompt_error(_PROMPT_BAD_ARGUMENTS, INVALID_PARAMS) from None
            raise _safe_prompt_error(_PROMPT_RENDER_FAILED, INTERNAL_ERROR) from None
        except Exception as exc:
            if _is_bad_arguments(exc):
                raise _safe_prompt_error(_PROMPT_BAD_ARGUMENTS, INVALID_PARAMS) from None
            raise _safe_prompt_error(_PROMPT_RENDER_FAILED, INTERNAL_ERROR) from None
