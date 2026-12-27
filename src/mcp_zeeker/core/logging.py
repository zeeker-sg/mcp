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


# ---------------------------------------------------------------------------
# Third-party stdlib log redaction (SAFE-1, PR 12)
# ---------------------------------------------------------------------------
#
# FastMCP, the MCP SDK, sse-starlette, httpx/httpcore and uvicorn log through the
# stdlib. Several of their lines can carry caller input or a full client IP:
#
#   fastmcp.server.mixins.mcp_operations  DEBUG "Handler called: call_tool %s with %s"
#                                         (tool / prompt arguments, resource URI)
#   fastmcp.server.server                 ERROR "Error calling tool %r" + exc_info
#                                         (traceback text names the caller's input)
#   mcp.server.*                          logger.exception(...) on transport faults,
#                                         DEBUG frames ("Received JSON: {body}")
#   sse_starlette.sse                     DEBUG "chunk: %s" (whole response bodies)
#   httpx                                 INFO  "HTTP Request: %s %s ..." (the upstream
#                                         URL, whose query holds filter values and
#                                         the search text)
#   httpcore.*                            DEBUG traces
#   uvicorn.access                        INFO  '%s - "%s %s HTTP/%s" %d' (full client
#                                         IP:port and the path WITH query string)
#   uvicorn.error                         "Exception in ASGI application" + exc_info
#
# A `logging.Filter` on a logger does not see records from its child loggers, so
# per-logger filters silently miss renamed or new modules. Instead one record
# factory sanitises every record whose logger is in these namespaces AT CREATION,
# before any handler (uvicorn's, FastMCP's rich handler, pytest's caplog) sees it:
#
#   * every DEBUG record: message replaced by a fixed literal, args dropped;
#   * every record: traceback and stack dropped, the exception CLASS name kept;
#   * httpx "HTTP Request": the URL loses its query string;
#   * uvicorn.access: the client address becomes the IP prefix, the path loses
#     its query string (the arg tuple keeps uvicorn's 5-field shape).
#
# Cost: one tuple scan of the logger name per record that is actually created
# (records below a logger's effective level are never created). No regex.
# tests/test_log_redaction.py pins the emitting logger names to these prefixes.

REDACTED_LOGGER_PREFIXES: tuple[str, ...] = (
    "fastmcp",
    "mcp",
    "sse_starlette",
    "httpx",
    "httpcore",
    "uvicorn",
    "starlette",
    "anyio",
    "h11",
)
REDACTED_DEBUG_MESSAGE = "third-party debug record redacted (SAFE-1)"


def _is_redacted_logger(name: str) -> bool:
    for prefix in REDACTED_LOGGER_PREFIXES:
        if name == prefix or name.startswith(prefix + "."):
            return True
    return False


def _strip_query(url: object) -> str:
    text = str(url)
    return text.split("?", 1)[0]


def _client_addr_prefix(addr: object) -> str:
    from mcp_zeeker.core.ip import ip_prefix

    text = str(addr or "")
    host = text.rsplit(":", 1)[0] if text.count(":") == 1 or text.startswith("[") else text
    host = host.strip("[]")
    return ip_prefix(host) or "-"


def redact_third_party_record(record: logging.LogRecord) -> logging.LogRecord:
    """Sanitise one stdlib record in place (see the block comment above)."""
    if not _is_redacted_logger(record.name):
        return record
    exc = record.exc_info[1] if isinstance(record.exc_info, tuple) else None
    had_exc = bool(record.exc_info) or bool(record.exc_text)
    record.exc_info = None
    record.exc_text = None
    record.stack_info = None
    if record.levelno < logging.INFO:
        record.msg = REDACTED_DEBUG_MESSAGE
        record.args = ()
        return record
    args = record.args
    if record.name.startswith("mcp.") and isinstance(args, tuple) and args:
        # MCP SDK INFO+ lines interpolate JSON-RPC method names and reasons the
        # CLIENT chose ("dropped %r: malformed params"); keep only non-text args.
        record.args = tuple(
            "<redacted>" if isinstance(a, (str, bytes, dict, list, tuple)) else a for a in args
        )
    elif record.name == "httpx" and isinstance(args, tuple) and len(args) == 5:
        record.args = (args[0], _strip_query(args[1]), *args[2:])
    elif record.name == "uvicorn.access" and isinstance(args, tuple) and len(args) == 5:
        record.args = (_client_addr_prefix(args[0]), args[1], _strip_query(args[2]), *args[3:])
    if had_exc:
        cls = type(exc).__name__ if exc is not None else "Exception"
        # Appended to the template; a class name contains no "%".
        record.msg = f"{record.msg} [exception class: {cls}]"
    return record


def _install_record_redaction() -> None:
    previous = logging.getLogRecordFactory()
    if getattr(previous, "_zeeker_redaction", False):
        return

    def factory(*args, **kwargs) -> logging.LogRecord:
        return redact_third_party_record(previous(*args, **kwargs))

    factory._zeeker_redaction = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)


def configure_logging() -> None:
    """Configure structlog once at process startup.

    Field set is LOCKED in config.LOG_FIELDS:
      request_id, tool, database, table, duration_ms, status, ip_prefix, error_code
    Plus structlog adds: event, level, timestamp.

    Callers MUST NOT log row contents or user-supplied filter values
    (OBS-04 / INJ-05).
    """
    _install_prompt_log_redaction()
    _install_record_redaction()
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
