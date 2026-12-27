"""
PERF-1 (acceptance-matrix row 12) — the process-wide upstream limiter, wired.

Every test here goes through the REAL `build_http_client()` (with an
instrumented in-process transport as the inner transport), because legacy
tests build bare `httpx.AsyncClient`s and would prove nothing about wiring.

The fake upstream (`_Upstream`) answers Datasette-shaped JSON and records, for
every request, the work class it ran under and whether a limiter slot covered
it (`in_flight_total >= concurrently active requests`). Assertions are about
state (in-flight, queued, admitted class), not wall-clock time; the only
latency is a small per-request sleep in the 50-search test so that test is not
vacuous (zero-latency requests never overlap).

Proven offline:
  - 50 concurrent default searches: peak concurrent upstream requests never
    exceeds the search share (< total < pool size); every search completes
    with every target answered (no fast failure).
  - A direct lookup is admitted while 50 searches hold the whole search
    share and more are queued.
  - The retry back-off sleep holds no slot.
  - The slot is held through the response-body read.
  - Every upstream request made by every tool (via the real app lifespan and
    FastMCP middleware) and by the FTS warmer is covered by a slot and runs
    in the expected class; shutdown cancels the warmer and drains the limiter.
  - Background work skips a whole pass under user load, and a target refused
    mid-pass is recorded as skipped (no upstream call).
  - A single search issues the same requests and returns the same result as
    through a plain client (legacy behaviour unchanged).

NOT proven offline: real pool behaviour under production latency (mock
transports have no connection pool), production percentiles and RSS — those
need the staging soak.
"""

from __future__ import annotations

import ast
from pathlib import Path

import anyio
import httpx
import pytest
from starlette.applications import Starlette
from structlog.testing import capture_logs

from mcp_zeeker import config
from mcp_zeeker.core.datasette_client import DatasetteClient
from mcp_zeeker.core.http_client import build_http_client
from mcp_zeeker.core.upstream_limiter import (
    BACKGROUND,
    DIRECT,
    SEARCH,
    WORK_CLASSES,
    AdmissionTally,
    current_work_class,
    upstream_work_class,
)

_DB = "zeeker-judgements"
_PREVIEW = {"title": "title", "url": "source_url", "date": None, "summary": None}

_JUDGMENTS_SUMMARY = {
    "tables": [
        {
            "name": "judgments",
            "hidden": False,
            "count": 219,
            "columns": ["id", "citation", "case_name", "decision_date", "source_url", "summary"],
            "primary_keys": ["id"],
            "fts_table": "judgments_fts",
        }
    ]
}


class _GatedBody(httpx.AsyncByteStream):
    def __init__(self, gate: anyio.Event, body: bytes) -> None:
        self._gate = gate
        self._body = body

    async def __aiter__(self):
        await self._gate.wait()
        yield self._body


class _Upstream:
    """Instrumented fake Datasette behind the real limited client."""

    def __init__(self, *, latency: float = 0.0) -> None:
        self.latency = latency
        self.client: httpx.AsyncClient | None = None
        self.active = 0
        self.peak = 0
        self.uncovered = 0
        self.log: list[tuple[str, str]] = []  # (kind, work_class)
        self.search_gate: anyio.Event | None = None
        self.body_gate: anyio.Event | None = None
        self.statuses: list[int] = []  # scripted statuses, consumed in order

    @property
    def limiter(self):
        return self.client.upstream_limiter

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    @staticmethod
    def kind(request: httpx.Request) -> str:
        path = request.url.path
        params = request.url.params
        if path == "/-/metadata.json":
            return "metadata"
        if path.endswith("/_zeeker_schemas.json"):
            return "schemas"
        if "sql" in params:
            return "sql"
        if "_search" in params:
            return "search"
        if path.count("/") == 1:
            return "summary"
        return "rows"

    async def handle(self, request: httpx.Request) -> httpx.Response:
        kind = self.kind(request)
        self.active += 1
        self.peak = max(self.peak, self.active)
        if self.limiter.in_flight_total < self.active:
            self.uncovered += 1
        self.log.append((kind, current_work_class()))
        try:
            if self.latency:
                await anyio.sleep(self.latency)
            if kind in ("search", "sql") and self.search_gate is not None:
                await self.search_gate.wait()
            if self.statuses:
                return httpx.Response(self.statuses.pop(0), json={"rows": []})
            if self.body_gate is not None:
                return httpx.Response(200, stream=_GatedBody(self.body_gate, b'{"rows": []}'))
            return httpx.Response(200, json=self.payload(kind))
        finally:
            self.active -= 1

    @staticmethod
    def payload(kind: str) -> dict:
        if kind == "metadata":
            return {"databases": {_DB: {"tables": {"judgments": {"description": "x"}}}}}
        if kind == "schemas":
            return {"columns": ["resource_name", "column_definitions"], "rows": []}
        if kind == "summary":
            return _JUDGMENTS_SUMMARY
        row = {
            "id": 1,
            "title": "A v B",
            "case_name": "A v B",
            "citation": "[2026] SGHC 1",
            "decision_date": "2026-01-01",
            "summary": "s",
            "source_url": "https://example.test/a",
            "_total": 1,
            "_score": -1.0,
        }
        return {
            "rows": [row],
            "columns": list(row),
            "next": None,
            "truncated": False,
            "filtered_table_rows_count": 1,
        }


@pytest.fixture
async def upstream():
    """A real limited client over the fake upstream, bound as DatasetteClient."""
    up = _Upstream()
    async with build_http_client(transport=up.transport()) as http:
        up.client = http
        token = DatasetteClient.bind(DatasetteClient(http))
        try:
            yield up
        finally:
            DatasetteClient.reset(token)
            DatasetteClient.clear_singleton()
    assert up.limiter.in_flight_total == 0
    assert up.limiter.queued_total == 0


def _targets(n: int) -> list[tuple[str, str, dict]]:
    return [(_DB, f"t{i}", dict(_PREVIEW)) for i in range(n)]


async def _wait_until(predicate, timeout: float = 2.0) -> None:
    with anyio.fail_after(timeout):
        while not predicate():
            await anyio.sleep(0.001)


# ---------------------------------------------------------------------------
# Search burst: bounded, complete, correct
# ---------------------------------------------------------------------------


async def test_fifty_concurrent_searches_bounded_and_complete(upstream) -> None:
    from mcp_zeeker.core.search import fan_out_search

    upstream.latency = 0.005
    n_targets = 20
    results: list[tuple] = []

    async def _one() -> None:
        results.append(await fan_out_search("contract", _targets(n_targets), 5))

    async with anyio.create_task_group() as tg:
        for _ in range(50):
            tg.start_soon(_one)

    lim = upstream.limiter
    # 50 searches × per-search cap 10 = 500 wanted; the process bound held.
    assert upstream.peak <= config.UPSTREAM_SEARCH_MAX
    assert lim.peak_in_flight <= config.UPSTREAM_SEARCH_MAX < config.UPSTREAM_MAX_CONCURRENCY
    assert config.UPSTREAM_MAX_CONCURRENCY < config.UPSTREAM_MAX_CONNECTIONS
    # ...and it was actually exercised (not vacuously low).
    assert upstream.peak == config.UPSTREAM_SEARCH_MAX
    assert upstream.uncovered == 0
    # Every search complete and correct: no fast failure, no cancellation.
    assert len(results) == 50
    for rows, totals, failed, statuses in results:
        assert failed == 0 and statuses == []
        assert len(totals) == n_targets and set(totals.values()) == {1}
        assert len(rows) == 5
    assert len(upstream.log) == 50 * n_targets
    assert {cls for _, cls in upstream.log} == {SEARCH}


async def test_single_search_unchanged_versus_plain_client(upstream) -> None:
    """Legacy behaviour for one call: same request count, same result."""
    from mcp_zeeker.core.search import fan_out_search

    limited = await fan_out_search("contract", _targets(7), 5)
    limited_requests = len(upstream.log)

    plain_log: list[str] = []

    async def _plain(request: httpx.Request) -> httpx.Response:
        kind = _Upstream.kind(request)
        plain_log.append(kind)
        return httpx.Response(200, json=_Upstream.payload(kind))

    async with httpx.AsyncClient(
        base_url=config.UPSTREAM_URL, transport=httpx.MockTransport(_plain)
    ) as plain_http:
        token = DatasetteClient.bind(DatasetteClient(plain_http))
        try:
            plain = await fan_out_search("contract", _targets(7), 5)
        finally:
            DatasetteClient.reset(token)

    assert limited_requests == len(plain_log) == 7
    assert limited[1:] == plain[1:]
    # `_citation` embeds the per-call retrieval timestamp; compare the rest.
    assert all(r["_citation"] for r in limited[0] + plain[0])
    strip = [{k: v for k, v in r.items() if k != "_citation"} for r in limited[0]]
    strip_plain = [{k: v for k, v in r.items() if k != "_citation"} for r in plain[0]]
    assert strip == strip_plain


async def test_direct_lookup_admitted_while_searches_saturate(upstream) -> None:
    from mcp_zeeker.core.search import fan_out_search

    lim = upstream.limiter
    upstream.search_gate = anyio.Event()
    results: list[tuple] = []

    async def _one() -> None:
        results.append(await fan_out_search("contract", _targets(20), 5))

    async with anyio.create_task_group() as tg:
        for _ in range(50):
            tg.start_soon(_one)
        await _wait_until(
            lambda: lim.in_flight(SEARCH) == config.UPSTREAM_SEARCH_MAX and lim.queued(SEARCH) > 0
        )
        queued_before = lim.queued(SEARCH)
        # A direct lookup (query_table / fetch shape) while the search share
        # is full and searches are queued: admitted without queueing.
        with upstream_work_class(DIRECT), anyio.fail_after(1.0):
            rows = await DatasetteClient.current().get_table_rows(_DB, "judgments", [])
        assert rows["rows"]
        assert ("rows", DIRECT) in upstream.log
        # The searches were still held and queued throughout.
        assert lim.in_flight(SEARCH) == config.UPSTREAM_SEARCH_MAX
        assert lim.queued(SEARCH) == queued_before
        upstream.search_gate.set()

    assert len(results) == 50
    assert all(failed == 0 for _, _, failed, _ in results)
    assert upstream.uncovered == 0


async def test_queued_targets_past_budget_are_failures_not_zero_hits(upstream, monkeypatch) -> None:
    """WR-260829 still holds with slot waiting inside the fan-out budget: a
    target still queued (or held) when the budget expires is a failure."""
    from mcp_zeeker.core.search import fan_out_search

    monkeypatch.setattr(config, "SEARCH_FAN_OUT_TIMEOUT_S", 0.05)
    upstream.search_gate = anyio.Event()  # never set: every target stalls
    results: list[tuple] = []

    async def _one() -> None:
        results.append(await fan_out_search("contract", _targets(20), 5))

    async with anyio.create_task_group() as tg:
        for _ in range(10):
            tg.start_soon(_one)

    for rows, totals, failed, statuses in results:
        assert rows == [] and totals == {}
        assert failed == 20 and statuses == [None] * 20
    # Cancelled holders and waiters released everything.
    assert upstream.limiter.in_flight_total == 0
    assert upstream.limiter.queued_total == 0


# ---------------------------------------------------------------------------
# Slot lifetime: retries and body reads
# ---------------------------------------------------------------------------


async def test_retry_backoff_holds_no_slot(upstream, monkeypatch) -> None:
    import mcp_zeeker.core.datasette_client as dc_mod

    in_flight_during_sleep: list[int] = []

    async def _fake_sleep(_delay: float) -> None:
        in_flight_during_sleep.append(upstream.limiter.in_flight_total)

    monkeypatch.setattr(dc_mod.asyncio, "sleep", _fake_sleep)
    upstream.statuses = [503]  # first attempt 503 → retry once → 200
    result = await DatasetteClient.current().get_table_rows(_DB, "judgments", [])
    assert result["rows"]
    assert in_flight_during_sleep == [0]
    assert len(upstream.log) == 2  # D-16 retry-once policy unchanged


async def test_slot_held_through_body_read(upstream) -> None:
    upstream.body_gate = anyio.Event()
    lim = upstream.limiter
    done = anyio.Event()

    async def _fetch() -> None:
        await DatasetteClient.current().get_table_rows(_DB, "judgments", [])
        done.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_fetch)
        await _wait_until(lambda: len(upstream.log) == 1 and upstream.active == 0)
        # Headers returned (handler finished) but the body is still pending.
        assert lim.in_flight_total == 1
        upstream.body_gate.set()
        await done.wait()
    assert lim.in_flight_total == 0


async def test_streaming_send_rejected(upstream) -> None:
    with pytest.raises(RuntimeError):
        async with upstream.client.stream("GET", "/x.json"):
            pass  # pragma: no cover
    assert upstream.limiter.in_flight_total == 0


def test_pool_is_never_the_queue() -> None:
    client = build_http_client()
    pool = client._transport._pool
    assert pool._max_connections == config.UPSTREAM_MAX_CONNECTIONS
    assert pool._max_connections > client.upstream_limiter.total
    assert pool._max_keepalive_connections >= client.upstream_limiter.total
    assert client.upstream_limiter.total == config.UPSTREAM_MAX_CONCURRENCY
    assert client.upstream_limiter.search_max == config.UPSTREAM_SEARCH_MAX


# ---------------------------------------------------------------------------
# Background work
# ---------------------------------------------------------------------------


async def test_warmer_skips_pass_under_user_load(upstream, monkeypatch) -> None:
    from mcp_zeeker.core.fts_warmer import FtsWarmer

    monkeypatch.setattr(config, "ALLOWED_DATABASES", (_DB,))
    lim = upstream.limiter
    gate = anyio.Event()

    async def _hold() -> None:
        async with lim.slot(SEARCH):
            await gate.wait()

    async with anyio.create_task_group() as tg:
        for _ in range(config.UPSTREAM_SEARCH_MAX + 1):
            tg.start_soon(_hold)
        await _wait_until(lambda: lim.queued(SEARCH) == 1)
        result = await FtsWarmer().warm_once()
        gate.set()
    assert result == {"status": "skipped_busy"}
    assert upstream.log == []


async def _with_background_share_held(lim, coro_fn):
    gate = anyio.Event()

    async def _hold_background() -> None:
        async with lim.slot(BACKGROUND):
            await gate.wait()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_hold_background)
        await _wait_until(lambda: lim.in_flight(BACKGROUND) == lim.background_max)
        try:
            return await coro_fn()
        finally:
            gate.set()


async def test_warmer_target_refused_midpass_is_skipped_not_failed(upstream, monkeypatch) -> None:
    """Background share already taken: each warm target is refused at
    admission (no upstream call) and recorded as skipped, never failed."""
    import mcp_zeeker.core.fts_warmer as warmer_mod

    monkeypatch.setattr(config, "ALLOWED_DATABASES", (_DB,))
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25_rrf")

    async def _targets_without_upstream(db, summary=None, visible=None):
        return [("judgments", dict(_PREVIEW), "judgments_fts", ["title"])], []

    monkeypatch.setattr(warmer_mod, "select_warm_targets", _targets_without_upstream)
    with capture_logs() as logs:
        result = await _with_background_share_held(
            upstream.limiter, warmer_mod.FtsWarmer().warm_once
        )
    assert result == {f"{_DB}.judgments": "skipped:busy"}
    assert not [e for e in logs if e["event"] == "fts_warm_table_failed"]
    assert upstream.log == []


async def test_warmer_discovery_refused_is_skipped_not_failed(upstream, monkeypatch) -> None:
    from mcp_zeeker.core.fts_warmer import FtsWarmer

    monkeypatch.setattr(config, "ALLOWED_DATABASES", (_DB,))
    with capture_logs() as logs:
        result = await _with_background_share_held(upstream.limiter, FtsWarmer().warm_once)
    assert result == {f"{_DB}.<discovery>": "skipped:busy"}
    assert not [e for e in logs if e["event"] == "fts_warm_discovery_failed"]
    assert upstream.log == []


async def test_warmer_requests_run_in_background_class(upstream, monkeypatch) -> None:
    from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache
    from mcp_zeeker.core.fts_warmer import FtsWarmer

    monkeypatch.setattr(config, "ALLOWED_DATABASES", (_DB,))
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25_rrf")
    dsc_token = DatabaseSummaryCache.bind(DatabaseSummaryCache(DatasetteClient.current(), ttl=60))
    try:
        result = await FtsWarmer().warm_once()
    finally:
        DatabaseSummaryCache.reset(dsc_token)
        DatabaseSummaryCache.clear_singleton()
    assert result == {f"{_DB}.judgments": "ok"}
    # Discovery and the warm dispatch run background; the single-flight
    # cache refresh runs direct (shared with user lookups).
    # PUB-1: the judgments index is known (declared fields), so the warm
    # dispatch takes the SQL path rather than the legacy `_search` fallback.
    assert [cls for kind, cls in upstream.log if kind in ("search", "sql")] == [BACKGROUND]
    assert {cls for _, cls in upstream.log} <= {BACKGROUND, DIRECT}
    assert upstream.limiter.peak_in_flight <= 1


# ---------------------------------------------------------------------------
# End to end: real lifespan + FastMCP middleware
# ---------------------------------------------------------------------------


@pytest.fixture
def lifespan_upstream(monkeypatch):
    """Patch the app lifespan's client factory to use the fake upstream."""
    import mcp_zeeker.app as app_mod

    up = _Upstream()

    def _factory():
        client = build_http_client(transport=up.transport())
        up.client = client
        return client

    monkeypatch.setattr(app_mod, "build_http_client", _factory)
    monkeypatch.setattr(config, "ALLOWED_DATABASES", (_DB,))
    yield up
    from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache
    from mcp_zeeker.core.fragment_join import ParentPKCache
    from mcp_zeeker.core.metadata_cache import MetadataCache

    for cls in (DatasetteClient, MetadataCache, DatabaseSummaryCache, ParentPKCache):
        cls.clear_singleton()


async def test_every_tool_request_admitted_in_expected_class(lifespan_upstream, monkeypatch):
    from fastmcp import Client

    from mcp_zeeker.app import lifespan
    from mcp_zeeker.server import mcp

    up = lifespan_upstream
    monkeypatch.setattr(config, "FTS_WARMER_ENABLED", False)
    calls = [
        ("list_tables", {"database": _DB}, {DIRECT}),
        ("describe_table", {"database": _DB, "table": "judgments"}, {DIRECT}),
        ("query_table", {"database": _DB, "table": "judgments"}, {DIRECT}),
        (
            "fetch",
            {"database": _DB, "table": "judgments", "url": "https://example.test/a"},
            {DIRECT},
        ),
        ("search", {"query": "contract", "databases": [_DB]}, {SEARCH}),
        ("list_databases", {}, {SEARCH}),
    ]
    seen: dict[str, set[str]] = {}
    async with lifespan(Starlette()):
        async with Client(mcp) as client:
            for name, args, _expected in calls:
                start = len(up.log)
                await client.call_tool(name, args, raise_on_error=False)
                seen[name] = {cls for _, cls in up.log[start:]}
        limiter = up.limiter
    for name, _args, expected in calls:
        assert seen[name], f"{name} made no upstream request"
        # Single-flight cache refreshes always run direct; the tool's own
        # dispatch runs in its configured class.
        assert seen[name] - {DIRECT} <= expected, (name, seen[name])
        assert expected & (seen[name] | {DIRECT}), (name, seen[name])
    assert {"search"} <= {k for k, c in up.log if c == SEARCH}
    assert all(cls in WORK_CLASSES for _, cls in up.log)
    assert up.uncovered == 0
    assert limiter.in_flight_total == 0 and limiter.queued_total == 0


async def test_lifespan_warmer_is_background_and_shutdown_drains(lifespan_upstream, monkeypatch):
    from mcp_zeeker.app import lifespan
    from mcp_zeeker.server import mcp

    up = lifespan_upstream
    monkeypatch.setattr(config, "FTS_WARMER_ENABLED", True)
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25_rrf")
    monkeypatch.setattr(config, "FTS_WARMER_INTERVAL_S", 10_000.0)

    async def _no_tools():
        return []

    monkeypatch.setattr(mcp, "list_tools", _no_tools)
    up.search_gate = anyio.Event()  # warm query stalls upstream until shutdown
    async with lifespan(Starlette()):
        await _wait_until(lambda: any(k in ("search", "sql") for k, _ in up.log))
        limiter = up.limiter
        assert limiter.in_flight(BACKGROUND) == 1
    # Shutdown cancelled the in-flight warm request and released its slot.
    assert limiter.in_flight_total == 0 and limiter.queued_total == 0
    assert [c for k, c in up.log if k in ("search", "sql")] == [BACKGROUND]
    assert up.uncovered == 0


# ---------------------------------------------------------------------------
# Observability
# ---------------------------------------------------------------------------


def test_upstream_admission_event_fields_locked() -> None:
    from mcp_zeeker.core.middleware.upstream_class import emit_upstream_admission
    from mcp_zeeker.core.upstream_limiter import UpstreamLimiter

    tally = AdmissionTally(upstream_requests=12, queued_requests=3, wait_ms_max=41.26)
    with capture_logs() as logs:
        emit_upstream_admission(
            "search", SEARCH, tally, UpstreamLimiter(total=4, direct_reserved=1, background_max=1)
        )
    assert len(logs) == 1
    event = logs[0]
    assert event["event"] == "upstream_admission"
    payload = set(event) - {"event", "log_level"}
    # request_id / ip_prefix arrive from contextvars in production.
    assert payload == set(config.UPSTREAM_ADMISSION_FIELDS) - {"request_id", "ip_prefix"}
    assert event["queued_requests"] == 3 and event["wait_ms_max"] == 41.3


def test_upstream_admission_event_silent_without_queueing() -> None:
    from mcp_zeeker.core.middleware.upstream_class import emit_upstream_admission

    with capture_logs() as logs:
        emit_upstream_admission("fetch", DIRECT, AdmissionTally(upstream_requests=2), None)
    assert logs == []


async def test_contended_tool_call_emits_one_admission_event(upstream) -> None:
    """Through the real middleware: a search that queued emits exactly one
    aggregate event; no query text or URL in it."""
    from fastmcp import Client

    from mcp_zeeker.server import mcp

    lim = upstream.limiter
    gate = anyio.Event()

    async def _hold() -> None:
        async with lim.slot(SEARCH):
            await gate.wait()

    secret = "zz-unique-query-text"
    with capture_logs() as logs:
        async with anyio.create_task_group() as tg:
            for _ in range(config.UPSTREAM_SEARCH_MAX):
                tg.start_soon(_hold)
            await _wait_until(lambda: lim.in_flight(SEARCH) == config.UPSTREAM_SEARCH_MAX)
            async with Client(mcp) as client:

                async def _release_soon() -> None:
                    await _wait_until(lambda: lim.queued(SEARCH) > 0)
                    gate.set()

                tg.start_soon(_release_soon)
                await client.call_tool(
                    "search",
                    {"query": secret, "databases": [_DB]},
                    raise_on_error=False,
                )
    events = [e for e in logs if e["event"] == "upstream_admission"]
    assert len(events) == 1
    assert events[0]["tool"] == "search" and events[0]["queued_requests"] >= 1
    assert secret not in repr(events[0])


# ---------------------------------------------------------------------------
# Static guard: one client, one limiter
# ---------------------------------------------------------------------------


def test_only_http_client_module_builds_httpx_clients() -> None:
    """No module may construct its own httpx client or transport — that would
    bypass the process-wide limiter."""
    src = Path(__file__).resolve().parents[1] / "src" / "mcp_zeeker"
    offenders = []
    for path in src.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if name in {"AsyncClient", "Client", "AsyncHTTPTransport", "HTTPTransport"}:
                    rel = path.relative_to(src).as_posix()
                    if rel != "core/http_client.py":
                        offenders.append(f"{rel}:{node.lineno}")
                if name == "build_http_client":
                    rel = path.relative_to(src).as_posix()
                    if rel != "app.py":
                        offenders.append(f"{rel}:{node.lineno}")
    assert offenders == []


async def test_direct_tools_succeed_while_search_share_saturated(lifespan_upstream, monkeypatch):
    """The brief's literal case: real `fetch` / `query_table` / `describe_table`
    tool calls (real lifespan, real FastMCP middleware, cold caches) while the
    whole search share is held and more searches are queued — they complete,
    and none of them queued for a slot (no `upstream_admission` event)."""
    from fastmcp import Client

    from mcp_zeeker.app import lifespan
    from mcp_zeeker.server import mcp

    up = lifespan_upstream
    monkeypatch.setattr(config, "FTS_WARMER_ENABLED", False)
    gate = anyio.Event()
    calls = [
        ("fetch", {"database": _DB, "table": "judgments", "url": "https://example.test/a"}),
        ("query_table", {"database": _DB, "table": "judgments"}),
        ("describe_table", {"database": _DB, "table": "judgments"}),
    ]
    async with lifespan(Starlette()):
        lim = up.limiter

        async def _hold() -> None:
            async with lim.slot(SEARCH):
                await gate.wait()

        with capture_logs() as logs:
            async with anyio.create_task_group() as tg:
                for _ in range(config.UPSTREAM_SEARCH_MAX + 25):
                    tg.start_soon(_hold)
                await _wait_until(lambda: lim.queued(SEARCH) == 25)
                async with Client(mcp) as client:
                    for name, args in calls:
                        with anyio.fail_after(2.0):
                            result = await client.call_tool(name, args, raise_on_error=False)
                        assert not result.is_error, (name, result)
                # Searches still saturated and queued throughout.
                assert lim.in_flight(SEARCH) == config.UPSTREAM_SEARCH_MAX
                assert lim.queued(SEARCH) == 25
                gate.set()
    assert {c for _, c in up.log} == {DIRECT}
    assert not [e for e in logs if e["event"] == "upstream_admission"]


async def test_list_databases_waits_behind_search_but_within_budget(lifespan_upstream, monkeypatch):
    """`list_databases` is a fan-out (one probe per database) and runs in the
    shared search class. Behind a saturated search share its probes queue
    FIFO; every search target ahead of them is cancelled by its own fan-out
    budget, so the probes are admitted within about one budget — far inside
    the 12 s probe ceiling — and the call completes."""
    from fastmcp import Client

    from mcp_zeeker.app import lifespan
    from mcp_zeeker.core.search import fan_out_search
    from mcp_zeeker.server import mcp

    up = lifespan_upstream
    monkeypatch.setattr(config, "FTS_WARMER_ENABLED", False)
    monkeypatch.setattr(config, "SEARCH_FAN_OUT_TIMEOUT_S", 0.2)
    up.search_gate = anyio.Event()  # search targets stall upstream
    async with lifespan(Starlette()):
        lim = up.limiter
        async with anyio.create_task_group() as tg:
            for _ in range(10):
                tg.start_soon(fan_out_search, "contract", _targets(20), 5)
            await _wait_until(lambda: lim.queued(SEARCH) > 0)
            async with Client(mcp) as client:
                with anyio.fail_after(3.0):
                    result = await client.call_tool("list_databases", {}, raise_on_error=False)
        up.search_gate.set()
    assert not result.is_error
    assert ("summary", SEARCH) in up.log
    assert lim.in_flight_total == 0 and lim.queued_total == 0
