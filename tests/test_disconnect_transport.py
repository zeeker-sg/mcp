"""PERF-1 — client disconnect and deadline expiry over the REAL transport.

Runs the mounted app under uvicorn (the `live_server` fixture: FastMCP
streamable HTTP, `stateless_http=True`) with the upstream replaced by the
offline catalog upstream. Needs to bind a local port, like every other
`live_server` test.

Finding locked in here: when the HTTP client goes away mid-call, the server
cancels the tool call — on the 2026-07-28 request path and on the legacy
handshake-era path alike. The handler's in-flight upstream requests are
cancelled (not left to run to completion), and every limiter and admission
counter returns to zero. The cancellation is NOT turned into an error
result: there is nobody left to send one to.

Not covered (open gate): a reverse proxy in front of the server. Whether a
proxy forwards the client's disconnect to the upstream connection is a
property of the proxy; the request deadline bounds the call either way.
"""

from __future__ import annotations

import json
import re
import time

import httpx
import pytest

import mcp_zeeker.app as app_module
from mcp_zeeker import config
from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache
from mcp_zeeker.core.datasette_client import DatasetteClient
from mcp_zeeker.core.fragment_join import ParentPKCache
from mcp_zeeker.core.metadata_cache import MetadataCache
from tests.perf.catalog_upstream import CatalogUpstream

pytestmark = pytest.mark.strict_fts_index

ACCEPT = "application/json, text/event-stream"
MODERN_VERSION = "2026-07-28"
MODERN_META = {
    "io.modelcontextprotocol/protocolVersion": MODERN_VERSION,
    "io.modelcontextprotocol/clientCapabilities": {},
    "io.modelcontextprotocol/clientInfo": {"name": "disconnect-test", "version": "1.0"},
}
CALLS = {
    "search": {"query": "retention", "databases": ["pdpc"]},
    "query_table": {"database": "pdpc", "table": "enforcement_decisions"},
}


@pytest.fixture
def server(monkeypatch, request):
    """(url, upstream, limiter getter) — the live app on the catalog upstream."""
    upstream = CatalogUpstream()
    clients: list = []
    real_build = app_module.build_http_client

    def build():
        client = real_build(transport=httpx.MockTransport(upstream))
        clients.append(client)
        return client

    monkeypatch.setattr(app_module, "build_http_client", build)
    # No background traffic: only the calls this test makes reach upstream.
    monkeypatch.setattr(config, "FTS_WARMER_ENABLED", False)
    url = request.getfixturevalue("live_server")
    yield url, upstream, lambda: clients[-1].upstream_limiter
    for cls in (MetadataCache, DatasetteClient, DatabaseSummaryCache, ParentPKCache):
        cls.clear_singleton()


def _post(url: str, tool: str, *, modern: bool, timeout: float) -> httpx.Response:
    body = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": tool, "arguments": CALLS[tool]},
    }
    headers = {"Content-Type": "application/json", "Accept": ACCEPT}
    if modern:
        body["params"]["_meta"] = MODERN_META
        headers |= {
            "MCP-Protocol-Version": MODERN_VERSION,
            "Mcp-Method": "tools/call",
            "Mcp-Name": tool,
        }
    return httpx.post(url, json=body, headers=headers, timeout=timeout)


def _result(resp: httpx.Response) -> dict:
    text = resp.text
    if "text/event-stream" in resp.headers.get("content-type", ""):
        text = next(line[len("data:") :] for line in text.splitlines() if line.startswith("data:"))
    return json.loads(text)["result"]


def _wait_until(predicate, seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _drained(limiter, upstream) -> bool:
    admission = limiter.search_admission
    return (
        upstream.in_flight == 0
        and limiter.in_flight_total == 0
        and limiter.queued_total == 0
        and admission.in_use == 0
        and admission.waiting == 0
    )


@pytest.mark.parametrize("modern", [True, False], ids=["2026-07-28", "legacy"])
@pytest.mark.parametrize("tool", sorted(CALLS))
def test_client_disconnect_cancels_the_call_and_drains(server, tool, modern) -> None:
    url, upstream, limiter = server
    warm = _post(url, tool, modern=modern, timeout=10)
    assert warm.status_code == 200 and not _result(warm).get("isError")
    in_one_call = len(upstream.seen)

    upstream.reset_records()
    upstream.completed = upstream.cancelled = 0
    upstream.latency_s = 5.0  # far longer than the test will wait
    with pytest.raises(httpx.TimeoutException):
        _post(url, tool, modern=modern, timeout=0.3)  # the client gives up and disconnects

    # The server noticed, cancelled the handler, and its upstream requests
    # were cancelled mid-flight — well before they could have completed.
    assert _wait_until(lambda: upstream.cancelled > 0 and _drained(limiter(), upstream))
    assert upstream.completed == 0, "cancelled, not left to run to completion"
    assert 0 < upstream.cancelled <= in_one_call

    # And the server is still healthy: the next call runs normally.
    upstream.latency_s = 0.0
    again = _post(url, tool, modern=modern, timeout=10)
    assert again.status_code == 200 and not _result(again).get("isError")
    assert _drained(limiter(), upstream)


def test_deadline_expiry_over_http_is_a_catalogued_error_with_a_request_id(
    server, monkeypatch
) -> None:
    """End to end: the deadline layer's fixed error passes up through the
    error-enrichment middleware, which appends the request ID."""
    url, upstream, limiter = server
    monkeypatch.setattr(config, "TOOL_DEADLINE_S", 0.3)
    assert _post(url, "query_table", modern=True, timeout=10).status_code == 200
    upstream.fail("pdpc", "enforcement_decisions", "other", "hang")
    started = time.monotonic()
    resp = _post(url, "query_table", modern=True, timeout=10)
    elapsed = time.monotonic() - started
    result = _result(resp)
    assert result["isError"] is True
    (block,) = result["content"]
    assert re.fullmatch(
        r"query_timeout: Query timed out \[request_id: [0-9a-f]{32}\]", block["text"]
    )
    assert 0.3 <= elapsed < 3.0
    assert _wait_until(lambda: _drained(limiter(), upstream))
    assert upstream.cancelled == 1
