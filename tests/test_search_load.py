"""PERF-1 — search under a burst: admitted whole, one wave, drained.

Deterministic: every burst runs on a virtual clock
(tests/perf/virtual_clock.py) against the offline catalog upstream, through
the real `search` tool and the whole middleware chain. Latencies are exact
multiples of the per-request latency; CPU time does not count.

OFFLINE MOCK evidence only. These lock in how the server's own admission
and deadlines behave; they say nothing about production latency, memory or
real connection-pool behaviour (open gates).

"Before" figures quoted in the comments were measured at the tip of the
previous change (per-request FIFO slots, fan-out cap 10, no admission) with
scripts/perf/search_load.py on the same upstream.
"""

from __future__ import annotations

import asyncio

import pytest

from mcp_zeeker import config
from tests.perf.catalog_upstream import (
    CatalogUpstream,
    add_synthetic_tables,
    catalog_env,
    synthetic_catalog,
)
from tests.perf.load import ALL_DATABASES, BurstResult, run_burst
from tests.perf.virtual_clock import run_virtual, virtual_now

pytestmark = pytest.mark.strict_fts_index

SCENARIOS = {
    "default": {},  # 50 default searches
    "all_six": {"search_args": ALL_DATABASES},  # 50 searches of every database
    "mixed": {"searches": 30, "direct": 20},  # 30 searches + 20 direct lookups
}


@pytest.fixture(params=["legacy", "bm25_rrf"])
def ranking(request, monkeypatch) -> str:
    """`legacy` (record targets only) and a ranked mode (passage targets too)."""
    monkeypatch.setattr(config, "SEARCH_RANKING", request.param)
    return request.param


def burst(latency_ms: int, **kwargs) -> BurstResult:
    return run_virtual(lambda: run_burst(latency_s=latency_ms / 1000, clock=virtual_now, **kwargs))


def _targets_per_search(result: BurstResult) -> int:
    assert result.upstream_requests % result.complete == 0
    return result.upstream_requests // result.complete


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
@pytest.mark.parametrize("latency_ms", [20, 50])
def test_every_search_completes_at_or_below_50_ms(ranking, scenario, latency_ms) -> None:
    kwargs = SCENARIOS[scenario]
    result = burst(latency_ms, **kwargs)
    searches = kwargs.get("searches", 50)
    assert (result.complete, result.partial, result.errored, result.shed) == (searches, 0, 0, 0)
    assert result.direct_ok == result.direct
    assert result.p95_ms < 1500, "inside the p95 target on this (mock) upstream"
    assert result.drained, "every limiter and admission counter is back at zero"
    assert result.peak_in_flight <= config.UPSTREAM_MAX_CONCURRENCY
    assert result.peak_admission_in_use <= config.UPSTREAM_SEARCH_MAX


def test_a_search_dispatches_in_one_wave(ranking) -> None:
    """Before: a search of all six databases (19 targets; 22 ranked) needed
    two or three waves under the fan-out cap of 10, even on an idle server.
    Now one round trip, whatever its size (the plan cap is the fan-out cap)."""
    result = burst(100, searches=1, search_args=ALL_DATABASES)
    assert result.complete == 1
    assert result.search_ms == [100.0]
    assert result.peak_in_flight == result.upstream_requests > 10
    assert config.SEARCH_FAN_OUT_CONCURRENCY == min(
        config.SEARCH_MAX_PLAN_TARGETS, config.UPSTREAM_SEARCH_MAX
    )


def test_broad_searches_at_100_ms_all_complete(ranking) -> None:
    """Before: 43 complete / 7 partial (legacy), 0 complete / 50 partial
    (ranked) — every search got a few slots and they ran out of time
    together. Admitted whole, all 50 complete."""
    result = burst(100, search_args=ALL_DATABASES)
    assert (result.complete, result.partial, result.errored, result.shed) == (50, 0, 0, 0)
    assert result.max_ms < config.SEARCH_DISPATCH_TIMEOUT_S * 1000
    assert result.drained


@pytest.mark.parametrize("latency_ms", [150, 200, 300])
def test_broad_searches_past_capacity_complete_or_fail_early_never_partial(
    ranking, latency_ms
) -> None:
    """Past what the upstream can serve in the budget, the server now
    finishes as many whole searches as fit and refuses the rest explicitly
    and early. Before (complete / partial / errored): 150 ms 12/38/0 legacy,
    0/50/0 ranked; 200 ms 0/47/3; 300 ms 0/29/21 — almost nothing complete,
    and every caller waited the full 2 s to learn it."""
    result = burst(latency_ms, search_args=ALL_DATABASES)
    before_complete = {150: 12, 200: 0, 300: 0}[latency_ms]
    assert result.complete >= 15 and result.complete > before_complete
    assert (result.partial, result.errored) == (0, 0), "an admitted search finishes whole"
    assert result.shed == 50 - result.complete
    # Fail early: refused within a few upstream round trips, not after the
    # whole dispatch budget.
    assert result.shed_p95_ms <= 2 * latency_ms
    # A refused search dispatched nothing: upstream work is exactly the
    # completed searches' targets.
    assert result.upstream_requests % result.complete == 0
    assert result.complete_p95_ms <= config.SEARCH_DISPATCH_TIMEOUT_S * 1000
    assert result.drained


def test_default_searches_at_300_ms_no_longer_error(ranking) -> None:
    """Before: 40 complete / 1 partial / 9 errored (legacy), 31 / 1 / 18
    (ranked)."""
    result = burst(300)
    assert result.complete >= 45
    assert (result.partial, result.errored) == (0, 0)
    assert result.shed == 50 - result.complete
    assert result.drained


@pytest.mark.parametrize("latency_ms", [20, 100, 300])
def test_direct_lookups_keep_their_reserve_in_a_mixed_burst(ranking, latency_ms) -> None:
    """As many direct lookups as the direct reserve, fired with 30 searches:
    every lookup succeeds and takes exactly as long as it does alone — it
    never waits behind a search. (Beyond the reserve a lookup competes for
    whatever slot is free; the 30 + 20 burst above covers that.)"""
    reserve = config.UPSTREAM_DIRECT_RESERVED
    alone = burst(latency_ms, searches=1, direct=1)
    mixed = burst(latency_ms, searches=30, direct=reserve)
    assert mixed.direct_ok == reserve and mixed.complete == 30
    assert sorted(set(mixed.direct_ms)) == alone.direct_ms
    assert mixed.peak_admission_in_use <= config.UPSTREAM_SEARCH_MAX
    assert mixed.peak_in_flight <= config.UPSTREAM_SEARCH_MAX + reserve
    assert mixed.drained


def test_a_ten_times_larger_catalog_does_not_change_a_burst(ranking, monkeypatch) -> None:
    """Unrelated catalog growth (120 extra collections, declared AND present
    upstream) changes nothing about a default-scope burst: same outcomes,
    same latencies, same upstream requests, same admission weight."""
    base = burst(50)

    grown = synthetic_catalog(config.CATALOG, collections=90, tables_per_collection=2)
    grown = synthetic_catalog(
        grown, collections=30, tables_per_collection=4, database="pdpc", prefix="other"
    )
    assert len(grown.collections) >= 10 * len(config.CATALOG.collections)
    monkeypatch.setattr(config, "CATALOG", grown)
    upstream = CatalogUpstream()
    add_synthetic_tables(upstream, grown)
    add_synthetic_tables(upstream, grown, prefix="other")
    big = burst(50, upstream=upstream)

    assert (big.complete, big.partial, big.errored, big.shed) == (50, 0, 0, 0)
    assert sorted(big.search_ms) == sorted(base.search_ms)
    assert big.upstream_requests == base.upstream_requests
    assert big.peak_admission_in_use == base.peak_admission_in_use
    assert big.drained


def test_an_unrelated_database_outage_does_not_change_a_scoped_burst(ranking) -> None:
    """A burst scoped to one database is identical — outcomes, latencies,
    upstream requests — whether or not another database is down: its
    summary hangs and every one of its targets hangs."""
    scope = {"databases": ["pdpc"]}
    healthy = burst(100, search_args=scope)

    upstream = CatalogUpstream()
    upstream.hang_summary("zeeker-judgements")
    upstream.fail_summary("sglawwatch", 503)
    for db in ("zeeker-judgements", "sglawwatch", "sg-parliament"):
        for table in [t["name"] for t in upstream.schema[db]["tables"]]:
            for channel in ("record", "passage"):
                upstream.fail(db, table, channel, "hang")
    degraded = burst(100, search_args=scope, upstream=upstream)

    assert (degraded.complete, degraded.shed, degraded.errored) == (50, 0, 0)
    assert sorted(degraded.search_ms) == sorted(healthy.search_ms)
    assert degraded.upstream_requests == healthy.upstream_requests
    assert upstream.databases_contacted() == {"pdpc"}
    assert degraded.drained


def test_capacity_is_never_exceeded_and_work_is_never_duplicated(ranking) -> None:
    result = burst(50, search_args=ALL_DATABASES)
    per_search = _targets_per_search(result)
    assert result.upstream_requests == 50 * per_search, "one request per planned target"
    # Whole searches only: the permits in use are always a multiple of one
    # search's targets, and never more than the search share.
    assert result.peak_admission_in_use == (config.UPSTREAM_SEARCH_MAX // per_search) * per_search
    assert result.peak_in_flight == result.peak_admission_in_use


def test_a_burst_leaves_the_server_ready_for_the_next_call(ranking) -> None:
    """After an over-capacity burst (searches refused, deadlines hit) the
    next search runs as on an idle server: nothing is stuck."""

    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            args = {"query": "retention", **ALL_DATABASES}
            await env.client.call_tool("search", args)
            upstream.latency_s = 0.4
            results = await asyncio.gather(
                *(env.client.call_tool("search", args, raise_on_error=False) for _ in range(40))
            )
            assert any(r.is_error for r in results) and any(not r.is_error for r in results)
            admission = env.limiter.search_admission
            assert (admission.in_use, admission.waiting) == (0, 0)
            assert env.limiter.in_flight_total == 0 and env.limiter.queued_total == 0
            started = virtual_now()
            after = await env.client.call_tool("search", args, raise_on_error=False)
            return after, virtual_now() - started

    after, elapsed = run_virtual(main)
    assert not after.is_error
    assert after.structured_content["pagination"]["failed_tables"] == 0
    assert elapsed == pytest.approx(0.4)
