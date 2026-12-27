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
        before: "unknown_database: Database not found"
        after:  "unknown_database: Database not found [request_id: abc123]"

Middleware ordering:
    Registered AFTER `RetrievedAtMiddleware` in `server.py`. FastMCP middleware
    is FIFO ("first added is first in, last out"), so RetrievedAt's
    `tool_started_at` contextvar remains BOUND while ErrorEnrichment runs the
    `try/except`. This preserves D6-09 / D6-10 ordering and the F-7-3 ordering
    note in 07-CONTEXT.md (RequestId at ASGI → OriginAllowlist at ASGI →
    RateLimit at ASGI → FastMCP RetrievedAt → FastMCP ErrorEnrichment → handler).

Scope (SAFE-1, PR 12 — supersedes the Phase 7 "ToolError only" scope):
    Every failure of a tool call is rendered here. Catalogued ToolErrors pass
    through with the request ID appended; argument-validation failures, unknown
    tool names and every other exception (FastMCP wraps handler exceptions as
    `ToolError("Error calling tool '<name>': <exception text>")` BELOW this
    middleware, so they arrive as an uncatalogued ToolError) are replaced by a
    fixed literal. See `ErrorEnrichmentMiddleware`.

INJ-05 carry-forward:
    The `request_id` contextvar value is an opaque hex string set by
    `RequestIdMiddleware` (a uuid4 hex unless the client supplies a value
    matching `_REQUEST_ID_PATTERN = ^[A-Za-z0-9_\\-]{1,128}$`). It cannot be
    used to smuggle user content into the error message — the regex bounds
    the character set and length.
"""

from __future__ import annotations

import httpx
import structlog
from fastmcp.exceptions import DisabledError, FastMCPError, NotFoundError, ToolError
from fastmcp.exceptions import ValidationError as FastMCPValidationError
from fastmcp.server.middleware import Middleware, MiddlewareContext
from mcp import MCPError
from mcp_types import INTERNAL_ERROR, INVALID_PARAMS
from pydantic import ValidationError as PydanticValidationError
from structlog.contextvars import get_contextvars

from mcp_zeeker.core.datasette_client import UpstreamCallFailed
from mcp_zeeker.core.errors import CATALOG, safe_tool_name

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
# The server advertises the resources capability but serves none (SAFE-1). A
# read of any URI is the same fixed literal; FastMCP's own error echoes the URI
# in both the message and `data`.
_RESOURCE_UNKNOWN = "invalid_query: Unknown resource"
_RESOURCE_FAILED = "Resource could not be read"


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


# Fixed tool-path literals (SAFE-1 / COMPAT-1, PR 12). Every argument-validation
# failure, unknown tool and non-catalogued exception is rendered as one of these.
# None interpolates anything: not the value, not the argument name (for an
# unexpected keyword the pydantic `loc` IS the caller's key), not the type.
_TOOL_UNKNOWN = "invalid_query: Unknown tool"
_ARG_UNKNOWN = "invalid_query: unknown argument"
_ARG_MISSING = "invalid_query: missing required argument"
_ARG_INVALID = "invalid_query: invalid argument value"
_FILTER_OP_INVALID = "invalid_filter_op: unsupported filter operator"
_CURSOR_INVALID = "invalid_cursor: cursor is malformed"
_UPSTREAM_FAILED = "upstream_unavailable: upstream call failed"
# No catalog code fits a server fault (the catalog is locked at 11), so — like
# the prompt renderer failure — this literal carries no prefix.
_TOOL_FAILED = "Tool call failed"

_UNKNOWN_ARG_TYPES = frozenset({"unexpected_keyword_argument", "extra_forbidden"})
_MISSING_ARG_TYPES = frozenset({"missing_argument", "missing"})


def _with_request_id(message: str) -> str:
    request_id = get_contextvars().get("request_id", "")
    return f"{message} [request_id: {request_id}]" if request_id else message


def _catalog_code(message: str) -> str | None:
    """The catalog code a ToolError message starts with, or None."""
    code, sep, _ = message.partition(": ")
    return code if sep and code in CATALOG else None


def _validation_literal(exc: BaseException) -> str:
    """Pick a fixed literal for an argument-validation failure.

    Reads only pydantic error `type`s and, for the two specialised codes, the
    shape of `loc` against DECLARED parameter names (`cursor`, `filters.N.op`).
    `loc` is never rendered.
    """
    cause: BaseException | None = exc
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, PydanticValidationError):
            break
        seen.add(id(cause))
        cause = cause.__cause__ or cause.__context__
    if not isinstance(cause, PydanticValidationError):
        return _ARG_INVALID
    errors = cause.errors(include_url=False, include_context=False, include_input=False)
    types = {e.get("type") for e in errors}
    if types & _UNKNOWN_ARG_TYPES:
        return _ARG_UNKNOWN
    if types & _MISSING_ARG_TYPES:
        return _ARG_MISSING
    locs = [tuple(e.get("loc") or ()) for e in errors]
    if locs and all(loc[:1] == ("cursor",) for loc in locs):
        return _CURSOR_INVALID
    if locs and all(len(loc) == 3 and loc[0] == "filters" and loc[2] == "op" for loc in locs):
        return _FILTER_OP_INVALID
    return _ARG_INVALID


def _is_upstream_failure(exc: BaseException) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        if isinstance(cur, (UpstreamCallFailed, httpx.HTTPError)):
            return True
        seen.add(id(cur))
        cur = cur.__cause__ or cur.__context__
    return False


def _root_cause(exc: BaseException) -> BaseException:
    cur, seen = exc, {id(exc)}
    while cur.__cause__ is not None and id(cur.__cause__) not in seen:
        cur = cur.__cause__
        seen.add(id(cur))
    return cur


class ErrorEnrichmentMiddleware(Middleware):
    """Render every tool-call failure as a fixed literal plus the request ID.

    * A ToolError whose prefix is a catalog code (raised by a sole-emission
      helper, or `query_timeout` from below) passes through with
      `[request_id: <hex>]` appended (ERR-03); without a bound request ID it is
      re-raised unmodified so in-process goldens keep their exact text.
    * Argument validation (FastMCP ValidationError / pydantic), an unknown tool
      name, and ANY other exception — including FastMCP's own
      `Error calling tool '<name>': <exception text>` wrapper — are replaced by a
      fixed literal. The original exception is not chained (`from None`).

    Server-side, a replaced fault is logged as `tool_error_masked` with only the
    tool name (one of the registered tools, else a placeholder) and the
    exception CLASS name — never its message or the arguments.
    """

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        # Contract with layers beneath (tests/test_protocol_surfaces.py):
        # - `Exception` only: CancelledError / anyio cancellation and every other
        #   BaseException propagate untouched so limiter slots and admission
        #   permits drain;
        # - a ToolError already carrying a catalogue prefix (e.g. a deadline
        #   layer's `query_timeout: ...`) passes through, plus the request ID;
        # - TimeoutError is not special-cased: it gets the generic literal.
        try:
            return await call_next(context)
        except (NotFoundError, DisabledError):
            raise ToolError(_with_request_id(_TOOL_UNKNOWN)) from None
        except FastMCPValidationError as exc:
            raise ToolError(_with_request_id(_validation_literal(exc))) from None
        except ToolError as exc:
            if _catalog_code(str(exc)) is not None:
                if not get_contextvars().get("request_id", ""):
                    raise
                raise ToolError(_with_request_id(str(exc))) from exc
            literal = self._mask(context, exc)
            raise ToolError(_with_request_id(literal)) from None
        except Exception as exc:
            if _is_bad_arguments(exc):
                raise ToolError(_with_request_id(_validation_literal(exc))) from None
            literal = self._mask(context, exc)
            raise ToolError(_with_request_id(literal)) from None

    @staticmethod
    def _mask(context: MiddlewareContext, exc: BaseException) -> str:
        root = _root_cause(exc)
        upstream = _is_upstream_failure(exc)
        logger.warning(
            "tool_error_masked",
            tool=safe_tool_name(getattr(context.message, "name", None)),
            error_class=type(root).__name__,
            error_code="upstream_unavailable" if upstream else None,
        )
        return _UPSTREAM_FAILED if upstream else _TOOL_FAILED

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

    async def on_read_resource(self, context: MiddlewareContext, call_next):
        """Render resource-read failures as fixed safe messages (SAFE-1).

        No resource is registered, so every read lands here as NotFoundError.
        The caller's URI is never echoed (FastMCP puts it in the message AND
        in `data`); the original exception is not chained.
        """
        try:
            return await call_next(context)
        except (NotFoundError, DisabledError):
            raise _safe_prompt_error(_RESOURCE_UNKNOWN, INVALID_PARAMS) from None
        except MCPError as exc:
            if exc.error.code == INVALID_PARAMS:
                raise _safe_prompt_error(_RESOURCE_UNKNOWN, INVALID_PARAMS) from None
            raise _safe_prompt_error(_RESOURCE_FAILED, INTERNAL_ERROR) from None
        except Exception:
            raise _safe_prompt_error(_RESOURCE_FAILED, INTERNAL_ERROR) from None
