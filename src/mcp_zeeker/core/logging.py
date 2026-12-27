# src/mcp_zeeker/core/logging.py
# Source: 01-RESEARCH.md Pattern J lines 769–811 (paste verbatim, import-path adjusted)
from __future__ import annotations

import logging

import structlog

from mcp_zeeker import config  # noqa: F401 — imported for LOG_FIELDS doc reference


class PromptLogRedactionFilter(logging.Filter):
    """Keep prompt arguments and rendered text out of FastMCP's stdlib log records.

    FastMCP logs prompt failures with the traceback attached
    (`Error rendering prompt ...`, `exc_info=True`); the exception text can carry
    the caller's query or the rendered prompt, and a validation error carries the
    offending input. Its DEBUG handler line also prints the raw `arguments`.
    Neither may reach a log line (INJ-05 / SAFE-1): the first keeps its message
    but loses the traceback, the second is dropped.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if "Handler called: get_prompt" in message:
            return False
        if message.startswith("Error rendering prompt"):
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return True


_PROMPT_LOGGERS = ("fastmcp.server.server", "fastmcp.server.mixins.mcp_operations")


def _install_prompt_log_redaction() -> None:
    for name in _PROMPT_LOGGERS:
        target = logging.getLogger(name)
        if not any(isinstance(f, PromptLogRedactionFilter) for f in target.filters):
            target.addFilter(PromptLogRedactionFilter())


def configure_logging() -> None:
    """Configure structlog once at process startup.

    Field set is LOCKED in config.LOG_FIELDS:
      request_id, tool, database, table, duration_ms, status, ip_prefix, error_code
    Plus structlog adds: event, level, timestamp.

    Callers MUST NOT log row contents or user-supplied filter values
    (OBS-04 / INJ-05).
    """
    _install_prompt_log_redaction()
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,  # pulls request_id etc.
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.dict_tracebacks,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        context_class=dict,
        cache_logger_on_first_use=True,
    )


def bind_request(request_id: str, ip_prefix: str) -> None:
    """Called from RequestIdMiddleware for every request."""
    structlog.contextvars.bind_contextvars(
        request_id=request_id,
        ip_prefix=ip_prefix,
    )


def clear_request() -> None:
    structlog.contextvars.clear_contextvars()
