"""Concurrent load through the real tools against the catalog upstream (PERF-1).

OFFLINE MOCK numbers: an in-process MockTransport with a fixed artificial
sleep per upstream request. They show how the server's own queueing,
admission and deadlines behave under a burst; they say nothing about
production latency, memory or real connection-pool behaviour.

Every call goes through the in-memory MCP client, so the whole server path
runs: middleware, deadline, admission, discovery, dispatch, merge, envelope.

`run_burst` is used by tests/test_search_load.py (deterministic
assertions on a virtual clock, tests/perf/virtual_clock.py) and by
scripts/perf/search_load.py (the before/after tables, in real time).
"""

from __future__ import annotations

import asyncio
import statistics
import time
from dataclasses import dataclass, field

from mcp_zeeker import config
from tests.perf.catalog_upstream import CatalogUpstream, catalog_env

SEARCH_ARGS = {"query": "retention"}
ALL_DATABASES = {"databases": list(config.ALLOWED_DATABASES)}
DIRECT_CALL = ("query_table", {"database": "pdpc", "table": "enforcement_decisions", "limit": 5})

# A search error whose text starts with this was shed at admission (it never
# dispatched); any other search error ran and had no completed target.
SHED_PREFIX = "upstream_unavailable: search capacity"


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))]


@dataclass
class BurstResult:
    """Outcome of one burst. Search calls are classified as:

    complete  success, failed_tables == 0
    partial   success, failed_tables > 0
    shed      error raised at admission, before any dispatch
    errored   any other error (no target completed)
    """

    latency_ms: float
    searches: int
    complete: int = 0
    partial: int = 0
    shed: int = 0
    errored: int = 0
    search_ms: list[float] = field(default_factory=list)  # every search call
    complete_ms: list[float] = field(default_factory=list)
    shed_ms: list[float] = field(default_factory=list)
    direct: int = 0
    direct_ok: int = 0
    direct_ms: list[float] = field(default_factory=list)
    peak_in_flight: int = 0
    upstream_requests: int = 0
    in_flight_after: int = 0
    queued_after: int = 0
    admission_in_use_after: int = 0
    admission_waiting_after: int = 0
    peak_admission_in_use: int = 0
    wall_ms: float = 0.0

    @property
    def drained(self) -> bool:
        """Every limiter and admission counter is back at zero."""
        return not (
            self.in_flight_after
            or self.queued_after
            or self.admission_in_use_after
            or self.admission_waiting_after
        )

    @property
    def complete_p95_ms(self) -> float:
        return _pct(self.complete_ms, 0.95)

    @property
    def shed_p95_ms(self) -> float:
        return _pct(self.shed_ms, 0.95)

    @property
    def p50_ms(self) -> float:
        return statistics.median(self.search_ms) if self.search_ms else 0.0

    @property
    def p95_ms(self) -> float:
        return _pct(self.search_ms, 0.95)

    @property
    def max_ms(self) -> float:
        return max(self.search_ms, default=0.0)

    @property
    def direct_p95_ms(self) -> float:
        return _pct(self.direct_ms, 0.95)

    def row(self) -> str:
        cells = [
            f"{self.latency_ms:.0f} ms",
            str(self.complete),
            str(self.partial),
            str(self.errored),
            str(self.shed),
            f"{self.p50_ms:.0f} / {self.p95_ms:.0f}",
            f"{self.complete_p95_ms:.0f}" if self.complete_ms else "-",
            f"{self.shed_p95_ms:.0f}" if self.shed_ms else "-",
        ]
        if self.direct:
            cells.append(f"{self.direct_ok}/{self.direct} ({self.direct_p95_ms:.0f})")
        return "| " + " | ".join(cells) + " |"


def table_header(*, mixed: bool = False) -> str:
    head = (
        "| per-request latency | complete | partial | errored | shed "
        "| p50 / p95 ms (all) | complete p95 ms | shed p95 ms |"
    )
    rule = "|---|---:|---:|---:|---:|---|---:|---:|"
    if mixed:
        head += " direct ok (p95 ms) |"
        rule += "---|"
    return head + "\n" + rule


async def run_burst(
    *,
    latency_s: float,
    searches: int = 50,
    direct: int = 0,
    search_args: dict | None = None,
    upstream: CatalogUpstream | None = None,
    fault=None,
    sleep=asyncio.sleep,
    clock=time.perf_counter,
) -> BurstResult:
    """Fire `searches` search calls and `direct` direct lookups at once on
    warm metadata caches, and wait for all of them.

    `fault(upstream)` is applied after the warm-up, just before the burst
    (for example: make one in-scope table slow, or hang it).

    `sleep` / `clock` are injectable so a virtual-time event loop can drive
    the same burst deterministically.
    """
    args = {**SEARCH_ARGS, **(search_args or {})}
    upstream = upstream or CatalogUpstream()
    result = BurstResult(latency_ms=latency_s * 1000, searches=searches, direct=direct)
    async with catalog_env(upstream) as env:
        # Warm-up at zero latency: populate the metadata caches.
        warm = await env.client.call_tool("search", args, raise_on_error=False)
        if direct:
            await env.client.call_tool(*DIRECT_CALL, raise_on_error=False)
        assert not warm.is_error, "warm-up search failed"
        upstream.reset_records()
        upstream.latency_s = latency_s
        if fault is not None:
            fault(upstream)

        async def one_search() -> None:
            t0 = clock()
            res = await env.client.call_tool("search", args, raise_on_error=False)
            took = (clock() - t0) * 1000
            result.search_ms.append(took)
            if res.is_error:
                if res.content[0].text.startswith(SHED_PREFIX):
                    result.shed += 1
                    result.shed_ms.append(took)
                else:
                    result.errored += 1
            elif res.structured_content["pagination"]["failed_tables"]:
                result.partial += 1
            else:
                result.complete += 1
                result.complete_ms.append(took)

        async def one_direct() -> None:
            t0 = clock()
            res = await env.client.call_tool(*DIRECT_CALL, raise_on_error=False)
            result.direct_ms.append((clock() - t0) * 1000)
            result.direct_ok += 0 if res.is_error else 1

        t0 = clock()
        await asyncio.gather(
            *(one_search() for _ in range(searches)), *(one_direct() for _ in range(direct))
        )
        result.wall_ms = (clock() - t0) * 1000
        result.peak_in_flight = upstream.peak_in_flight
        result.upstream_requests = len(upstream.seen)
        result.in_flight_after = env.limiter.in_flight_total
        result.queued_after = env.limiter.queued_total
        admission = getattr(env.limiter, "search_admission", None)
        if admission is not None:
            result.admission_in_use_after = admission.in_use
            result.admission_waiting_after = admission.waiting
            result.peak_admission_in_use = admission.peak_in_use
    return result
