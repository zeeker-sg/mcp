"""
SAFE-1 (matrix row 11) — no stdlib log record from a third-party library can carry
tool or prompt arguments, a resource URI, a response body, an exception message, or a
full client IP, at ANY level.

`core/logging.py` installs one record factory that sanitises records from the
FastMCP, MCP SDK, sse-starlette, httpx/httpcore and uvicorn namespaces at creation.
These tests:

1. pin the emitting loggers (the module-level `logger` objects of the lines that
   leaked) to the redacted namespaces, so an upgrade that moves one outside them
   fails here instead of silently disabling the redaction;
2. emit the leaky lines through those real logger objects with a canary and prove
   what reaches a handler (pytest's caplog stands in for any handler).
"""

from __future__ import annotations

import inspect
import logging

import httpx
import pytest

import mcp_zeeker.app  # noqa: F401  (configure_logging() runs at import)
from mcp_zeeker.core import logging as zlog

CANARY = "ZK_LOG_CANARY_c41d"
FULL_IP = "203.0.113.77"


def _emitting_loggers() -> dict[str, logging.Logger]:
    import fastmcp.server.mixins.mcp_operations as ops
    import fastmcp.server.server as srv
    import httpcore._async.connection as hc_conn
    import httpx._client as hx_client
    import mcp.server.runner as runner
    import mcp.server.streamable_http as sh
    import mcp.server.streamable_http_manager as shm
    import sse_starlette.sse as sse
    import uvicorn.protocols.http.h11_impl as h11_impl

    # uvicorn names its loggers inline; pin the literal it uses.
    src = inspect.getsource(h11_impl)
    assert 'getLogger("uvicorn.access")' in src and 'getLogger("uvicorn.error")' in src
    return {
        "fastmcp tool/prompt/resource handlers (DEBUG args)": ops.logger,
        "fastmcp 'Error calling tool' (exc_info)": srv.logger,
        "mcp runner (logger.exception)": runner.logger,
        "mcp streamable http (logger.exception)": sh.logger,
        "mcp session manager": shm.logger,
        "sse-starlette chunk dump (DEBUG)": sse.logger,
        "httpx request line (URL with query)": hx_client.logger,
        "httpcore traces (DEBUG)": hc_conn.logger,
        "uvicorn access log (client IP, path+query)": logging.getLogger("uvicorn.access"),
        "uvicorn error log (exc_info)": logging.getLogger("uvicorn.error"),
    }


def test_record_factory_is_installed():
    assert getattr(logging.getLogRecordFactory(), "_zeeker_redaction", False)


@pytest.mark.parametrize("label", list(_emitting_loggers()))
def test_emitting_logger_is_in_a_redacted_namespace(label):
    logger = _emitting_loggers()[label]
    assert zlog._is_redacted_logger(logger.name), (label, logger.name)


def _raise_with_canary():
    try:
        raise ValueError(f"caller text {CANARY}")
    except ValueError:
        return __import__("sys").exc_info()


@pytest.mark.parametrize("label", list(_emitting_loggers()))
def test_no_record_level_carries_caller_text(label, caplog):
    logger = _emitting_loggers()[label]
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        logger.debug("Handler called: call_tool %s with %s", "query_table", {"q": CANARY})
        logger.debug(f"Received JSON: {CANARY}")
        logger.debug("chunk: %s", CANARY.encode())
        logger.error("Error calling tool %r", "list_tables", exc_info=_raise_with_canary())
        logger.warning("boom", stack_info=True)
    recs = [r for r in caplog.records if r.name == logger.name]
    assert len(recs) == 5
    for rec in recs:
        assert rec.exc_info is None and rec.exc_text is None and rec.stack_info is None
        assert CANARY not in rec.getMessage()
        if rec.levelno < logging.INFO:
            assert rec.getMessage() == zlog.REDACTED_DEBUG_MESSAGE
    # The error keeps its template and the exception CLASS name only.
    err = next(r for r in recs if r.levelno == logging.ERROR)
    expected_tool = "'<redacted>'" if logger.name.startswith("mcp.") else "'list_tables'"
    assert err.getMessage() == f"Error calling tool {expected_tool} [exception class: ValueError]"
    assert CANARY not in caplog.text


def test_mcp_sdk_text_args_are_redacted(caplog):
    """MCP SDK INFO+ lines interpolate client-chosen method names
    (`dropped %r: malformed params`): text args are replaced, numbers kept."""
    import mcp.server.runner as runner

    with caplog.at_level(logging.INFO, logger=runner.logger.name):
        runner.logger.warning("dropped %r: malformed params", f"x/{CANARY}")
        runner.logger.warning("Refusing to open a new session: %d sessions", 7)
    msgs = [r.getMessage() for r in caplog.records if r.name == runner.logger.name]
    assert msgs == [
        "dropped '<redacted>': malformed params",
        "Refusing to open a new session: 7 sessions",
    ]


def test_httpx_request_line_loses_query(caplog):
    logger = logging.getLogger("httpx")
    url = httpx.URL(f"http://datasette:8001/pdpc/t.json?_search={CANARY}&court__exact={CANARY}")
    with caplog.at_level(logging.INFO, logger="httpx"):
        logger.info('HTTP Request: %s %s "%s %d %s"', "GET", url, "HTTP/1.1", 200, "OK")
    (rec,) = [r for r in caplog.records if r.name == "httpx"]
    assert (
        rec.getMessage() == 'HTTP Request: GET http://datasette:8001/pdpc/t.json "HTTP/1.1 200 OK"'
    )


@pytest.mark.parametrize(
    ("client_addr", "expected_prefix"),
    [(f"{FULL_IP}:54321", "203.0.113"), ("[2001:db8::1]:443", None), ("garbage", None)],
)
def test_uvicorn_access_line_has_ip_prefix_and_no_query(caplog, client_addr, expected_prefix):
    from uvicorn.logging import AccessFormatter

    from mcp_zeeker.core.ip import ip_prefix

    logger = logging.getLogger("uvicorn.access")
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        logger.info(
            '%s - "%s %s HTTP/%s" %d', client_addr, "POST", f"/mcp/?token={CANARY}", "1.1", 200
        )
    (rec,) = [r for r in caplog.records if r.name == "uvicorn.access"]
    addr, method, path, version, status = rec.args
    assert path == "/mcp/" and CANARY not in rec.getMessage()
    assert FULL_IP not in rec.getMessage()
    if expected_prefix is not None:
        assert addr == expected_prefix == ip_prefix(FULL_IP)
    assert "2001:db8::1" not in str(addr)
    # uvicorn's own formatter still accepts the 5-field tuple.
    AccessFormatter(fmt="%(client_addr)s %(request_line)s %(status_code)s").format(rec)


def test_own_namespace_is_untouched(caplog):
    """mcp_zeeker logs through structlog; a stdlib record outside the redacted
    namespaces (e.g. a test's own logger) is passed through unchanged."""
    logger = logging.getLogger("tests.redaction_probe")
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        logger.debug("kept %s", "verbatim")
    assert caplog.records[-1].getMessage() == "kept verbatim"
