"""Latency/concurrency measurement on top of the offline upstream harness.

Numbers produced here are OFFLINE MOCK numbers (in-process MockTransport with a
fixed artificial sleep per upstream request). They say nothing about production
latency; they exist so a later PR can show "upstream work per call did not grow".

Future PRs extend this by passing a mixed list of scenarios to ``run_load`` (50
concurrent mixed requests), swapping ``FakeUpstream`` for a larger synthetic
catalog (10x), or cancelling the gathered tasks (cancellation/drain tests).
"""

from __future__ import annotations

import asyncio
import statistics
import time
from dataclasses import dataclass

from tests.perf.harness import SCENARIOS, Scenario, legacy_env, run_calls


@dataclass
class LoadResult:
    scenario: str
    concurrency: int
    calls: int
    upstream_requests_per_call: float
    peak_in_flight: int
    p50_ms: float
    p95_ms: float


def _pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))]


async def run_load(
    scenario: Scenario, *, concurrency: int, calls: int, latency_s: float
) -> LoadResult:
    """Run ``calls`` repetitions of ``scenario``, at most ``concurrency`` in flight (warm)."""
    async with legacy_env(latency_s=latency_s, failures=scenario.failures) as env:
        await run_calls(env.client, scenario.calls)  # warm-up: populate caches
        env.upstream.reset_records()
        sem = asyncio.Semaphore(concurrency)
        durations: list[float] = []

        async def one() -> None:
            async with sem:
                t0 = time.perf_counter()
                await run_calls(env.client, scenario.calls)
                durations.append((time.perf_counter() - t0) * 1000)

        await asyncio.gather(*(one() for _ in range(calls)))
        return LoadResult(
            scenario=scenario.name,
            concurrency=concurrency,
            calls=calls,
            upstream_requests_per_call=len(env.upstream.paths) / calls,
            peak_in_flight=env.upstream.peak_in_flight,
            p50_ms=statistics.median(durations),
            p95_ms=_pct(durations, 0.95),
        )


async def run_cold(scenario: Scenario, *, latency_s: float) -> tuple[int, float]:
    """One cold-cache call: (upstream requests, wall ms)."""
    async with legacy_env(latency_s=latency_s, failures=scenario.failures) as env:
        t0 = time.perf_counter()
        await run_calls(env.client, scenario.calls)
        return len(env.upstream.paths), (time.perf_counter() - t0) * 1000


def representative() -> tuple[Scenario, ...]:
    return SCENARIOS
