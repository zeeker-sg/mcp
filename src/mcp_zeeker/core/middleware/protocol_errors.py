"""
Protocol-level error redaction (SAFE-1, PR 12).

Two MCP SDK error paths run BELOW every FastMCP middleware hook and echo caller
input back to the client:

1. ``Method not found`` — `mcp.server.runner` raises
   ``MCPError(METHOD_NOT_FOUND, "Method not found", data=<the requested method>)``
   for any method without a handler, on both the handshake and the 2026-07-28
   paths. `MethodNotFoundRedaction` is an SDK `ServerMiddleware` (it wraps lookup
   and the handler) that drops `data` and appends the request ID.

2. Malformed JSON-RPC envelopes — `mcp.server.streamable_http` answers HTTP 400
   ``"Validation error: <pydantic text>"``, and the pydantic text quotes the
   whole offending message (``input_value=...``). This happens in the transport,
   before the runner, so the only place to intercept it is the ASGI response.
   `TransportErrorRedactionMiddleware` wraps the MCP mount and touches ONLY
   HTTP 400 JSON responses (successful and SSE responses stream through
   untouched — no buffering, no body scan): their JSON-RPC ``error.message`` is
   replaced by a fixed literal plus the request ID and ``error.data`` is dropped.
   The JSON-RPC ``code`` and ``id`` are preserved.
"""

from __future__ import annotations

import json

from mcp import MCPError
from mcp_types import METHOD_NOT_FOUND
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from structlog.contextvars import get_contextvars

METHOD_NOT_FOUND_MESSAGE = "Method not found"
INVALID_MESSAGE = "Invalid JSON-RPC message"
PARSE_ERROR_MESSAGE = "Parse error"
_BUFFER_CAP = 64 * 1024


def _with_request_id(message: str) -> str:
    request_id = get_contextvars().get("request_id", "")
    return f"{message} [request_id: {request_id}]" if request_id else message


class MethodNotFoundRedaction:
    """SDK `ServerMiddleware`: `Method not found` without the echoed method name."""

    async def __call__(self, ctx, call_next):
        try:
            return await call_next(ctx)
        except MCPError as exc:
            if exc.error.code != METHOD_NOT_FOUND:
                raise
            raise MCPError(
                code=METHOD_NOT_FOUND, message=_with_request_id(METHOD_NOT_FOUND_MESSAGE)
            ) from None


def _safe_error_body(body: bytes) -> bytes | None:
    """Return a redacted JSON-RPC error body, or None to pass the original through."""
    try:
        doc = json.loads(body)
    except ValueError:
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("error"), dict):
        return None
    error = doc["error"]
    message = error.get("message")
    if not isinstance(message, str):
        return None
    if message.startswith("Parse error"):
        literal = PARSE_ERROR_MESSAGE
    elif message.startswith("Validation error"):
        literal = INVALID_MESSAGE
    else:
        return None
    safe_error = {"code": error.get("code"), "message": _with_request_id(literal)}
    out = {"jsonrpc": doc.get("jsonrpc", "2.0"), "id": doc.get("id"), "error": safe_error}
    return json.dumps(out, separators=(",", ":")).encode()


class TransportErrorRedactionMiddleware:
    """ASGI wrapper for the MCP mount (see module docstring, path 2)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        held_start: Message | None = None
        chunks: list[bytes] = []
        size = 0

        async def guarded_send(message: Message) -> None:
            nonlocal held_start, size
            if held_start is None and message["type"] == "http.response.start":
                headers = dict(message.get("headers", []))
                ctype = headers.get(b"content-type", b"")
                if message.get("status") == 400 and ctype.startswith(b"application/json"):
                    held_start = message
                    return
                await send(message)
                return
            if held_start is None or message["type"] != "http.response.body":
                await send(message)
                return
            body = message.get("body", b"")
            size += len(body)
            if size <= _BUFFER_CAP:
                chunks.append(body)
            if message.get("more_body", False):
                return
            original = b"".join(chunks)
            safe = _safe_error_body(original) if size <= _BUFFER_CAP else None
            if safe is None and size > _BUFFER_CAP:
                safe = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": _with_request_id(INVALID_MESSAGE)},
                    },
                    separators=(",", ":"),
                ).encode()
            out = original if safe is None else safe
            headers = [
                (k, v) for k, v in held_start.get("headers", []) if k.lower() != b"content-length"
            ]
            headers.append((b"content-length", str(len(out)).encode()))
            await send({**held_start, "headers": headers})
            await send({"type": "http.response.body", "body": out, "more_body": False})

        await self.app(scope, receive, guarded_send)
