# src/mcp_zeeker/core/middleware/deadline.py
"""PERF-1 — one end-to-end deadline per tool call.

Opens the request deadline (`config.tool_deadline_s(tool)`) around the tool
handler. The handler's own budgets (`core.deadline.budget` / `clamp`) are cut
to what is left, so admission, slot waits, discovery, retries and dispatch
all happen inside it. This middleware makes no upstream request and takes no
limiter or admission permit itself: a call that needs no upstream work pays
only for setting a contextvar and a timer.

When the deadline runs out the handler is cancelled and its outstanding
upstream work is drained (every slot and permit is released by unwinding).
The call then fails with a CATALOGUED, fixed-text ToolError raised HERE,
beneath the error-enrichment middleware, which appends the request ID:

    search                -> upstream_unavailable: search did not finish in time; retry later
    every other tool      -> query_timeout: Query timed out

Search normally never reaches this: its own budgets end before the request
deadline, so it returns what completed (`partial`) or its own error.

Only THIS scope's expiry is converted (the scope absorbs only its own
cancellation). A
cancellation from outside — client disconnect, shutdown — is never caught:
it propagates as cancellation after the same cleanup.

list_databases: `upstream_unavailable: upstream call failed` — the code its
own probe timeouts already use.

Emits the `request_budget` event (`config.REQUEST_BUDGET_FIELDS`) with
outcome "expired". Durations and counts only.
"""

from __future__ import annotations

from fastmcp.server.middleware import Middleware, MiddlewareContext

from mcp_zeeker import config
from mcp_zeeker.core import deadline
from mcp_zeeker.core.errors import (
    raise_query_timeout,
    raise_search_deadline,
    raise_upstream_unavailable,
)

# The fixed error a tool's deadline expiry becomes. A tool not listed is a
# direct lookup: query_timeout.
_EXPIRY_ERRORS = {
    "search": raise_search_deadline,
    "list_databases": raise_upstream_unavailable,
}


class DeadlineMiddleware(Middleware):
    async def on_call_tool(self, context: MiddlewareContext, call_next):
        tool = context.message.name
        with deadline.budget(config.tool_deadline_s(tool)):
            request = deadline.current()
            return await call_next(context)
        # Reached only when the handler was cancelled by the scope above and
        # the scope absorbed that cancellation — i.e. the request deadline
        # ran out. A handler that returned or raised left through the `with`;
        # a cancellation from outside is not absorbed and propagated.
        deadline.emit_request_budget(tool, "expired", request=request)
        _EXPIRY_ERRORS.get(tool, raise_query_timeout)()
