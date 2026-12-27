# src/mcp_zeeker/core/middleware/upstream_class.py
"""PERF-1 — classify each tool call's upstream work and report contention.

Sets the upstream work class (`config.UPSTREAM_TOOL_WORK_CLASSES`; unlisted
tools run in the shared "search" class) for the duration of the tool call.
The class lives in a contextvar, so fan-out child tasks inherit it and the
lifespan client's limiter reads it at `send()` time.

Also tallies the call's upstream admissions and, only when at least one
request had to queue for a slot, emits ONE `upstream_admission` event with
the locked `config.UPSTREAM_ADMISSION_FIELDS` (aggregate counts only — no
query, URL or filter value). The locked `tool_call` line is untouched.
"""

from __future__ import annotations

import structlog
from fastmcp.server.middleware import Middleware, MiddlewareContext

from mcp_zeeker import config
from mcp_zeeker.core.upstream_limiter import (
    SEARCH,
    AdmissionTally,
    admission_tally,
    upstream_work_class,
)

logger = structlog.get_logger()


def emit_upstream_admission(tool: str, work_class: str, tally: AdmissionTally, limiter) -> None:
    """Emit the contention event for one tool call (no-op when nothing queued)."""
    if tally.queued_requests == 0:
        return
    snapshot = limiter.snapshot() if limiter is not None else {"in_flight": 0, "queued": 0}
    logger.info(
        "upstream_admission",
        tool=tool,
        work_class=work_class,
        upstream_requests=tally.upstream_requests,
        queued_requests=tally.queued_requests,
        wait_ms_max=round(tally.wait_ms_max, 1),
        in_flight=snapshot["in_flight"],
        queued=snapshot["queued"],
    )


def _current_limiter():
    from mcp_zeeker.core.datasette_client import DatasetteClient

    try:
        return DatasetteClient.current().upstream_limiter
    except RuntimeError:
        return None


class UpstreamClassMiddleware(Middleware):
    async def on_call_tool(self, context: MiddlewareContext, call_next):
        tool = context.message.name
        work_class = config.UPSTREAM_TOOL_WORK_CLASSES.get(tool, SEARCH)
        with upstream_work_class(work_class), admission_tally() as tally:
            try:
                return await call_next(context)
            finally:
                emit_upstream_admission(tool, work_class, tally, _current_limiter())
