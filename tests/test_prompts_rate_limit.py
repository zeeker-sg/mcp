"""
SAFE-1 — prompts share the per-IP rate limit with every other MCP surface.

The limiter is ASGI-level (core/middleware/rate_limit.py) and never reads the
JSON-RPC body, so `prompts/get` and `prompts/list` must drain the SAME bucket
as `tools/call`. Driven through the full production chain (RequestId ->
Origin -> RateLimit -> MCP) with a non-loopback client IP taken from
X-Forwarded-For (loopback callers bypass the limiter by design).
"""

from __future__ import annotations

import itertools
import json

from mcp_zeeker import config

_UNIQUE = itertools.count(1)


def _body(method: str, params: dict) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()


MIXED = [
    ("prompts/get", {"name": "search_judgements", "arguments": {"query": "q"}}),
    ("prompts/list", {}),
    ("tools/call", {"name": "list_databases", "arguments": {}}),
]


async def test_prompts_and_tools_consume_one_shared_bucket(asgi_client):
    ip = f"203.0.113.{next(_UNIQUE) % 250 + 1}"
    headers = {
        "x-forwarded-for": ip,
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
    }

    statuses: list[int] = []
    for i in range(config.RATE_BURST):
        method, params = MIXED[i % len(MIXED)]
        try:
            resp = await asgi_client.post("/mcp/", headers=headers, content=_body(method, params))
            statuses.append(resp.status_code)
        except Exception:
            # MCP lifespan is not running under ASGITransport; the request still
            # passed the limiter (and consumed a token) before failing inside.
            statuses.append(-1)
    assert 429 not in statuses, "burst of 20 mixed requests must all pass the limiter"

    # The 21st request — a prompts/get, then a prompts/list — is rejected by the
    # shared bucket before any JSON-RPC handling.
    for method, params in (MIXED[0], MIXED[1]):
        resp = await asgi_client.post("/mcp/", headers=headers, content=_body(method, params))
        assert resp.status_code == 429
        assert resp.json()["error"]["code"] == "rate_limited"
        assert resp.headers["retry-after"].isdigit()
        assert resp.headers.get("x-request-id")


async def test_prompts_alone_exhaust_the_bucket(asgi_client):
    ip = f"198.51.100.{next(_UNIQUE) % 250 + 1}"
    headers = {"x-forwarded-for": ip, "content-type": "application/json"}
    for i in range(config.RATE_BURST):
        method, params = MIXED[i % 2]  # only prompts/get and prompts/list
        try:
            await asgi_client.post("/mcp/", headers=headers, content=_body(method, params))
        except Exception:
            pass
    resp = await asgi_client.post(
        "/mcp/", headers=headers, content=_body("tools/call", MIXED[2][1])
    )
    assert resp.status_code == 429, "prompt requests must have drained the tool-call bucket"
