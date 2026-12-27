"""PERF-1 — one end-to-end deadline per tool call, through the real tools.

Every scenario runs on a virtual clock (tests/perf/virtual_clock.py): a
twelve-second deadline is exercised exactly, in milliseconds of real time.

What is proven here:
  * each expiry path leaves the deadline layer as a catalogued, fixed-text
    ToolError — never a bare timeout or a cancellation turned into an error;
  * a cancellation from outside is never converted: it propagates;
  * search returns what completed as `partial` and reports the rest;
  * every limiter and admission counter is back at zero afterwards.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
import structlog
from fastmcp.exceptions import ToolError
from structlog.testing import capture_logs

from mcp_zeeker import config
from mcp_zeeker.core import deadline
from mcp_zeeker.core.middleware.deadline import DeadlineMiddleware
from mcp_zeeker.core.middleware.error_enrichment import ErrorEnrichmentMiddleware
from mcp_zeeker.core.middleware.upstream_class import UpstreamClassMiddleware
from mcp_zeeker.core.upstream_limiter import DIRECT
from mcp_zeeker.server import mcp
from tests.perf.catalog_upstream import CatalogUpstream, catalog_env
from tests.perf.virtual_clock import run_virtual, virtual_now

pytestmark = pytest.mark.strict_fts_index

QUERY_TIMEOUT = "query_timeout: Query timed out"
SEARCH_DEADLINE = "upstream_unavailable: search did not finish in time; retry later"
SEARCH_SHED = "upstream_unavailable: search capacity is busy; retry later"
SEARCH_UNAVAILABLE = "upstream_unavailable: all search targets failed"
UPSTREAM_UNAVAILABLE = "upstream_unavailable: upstream call failed"

SIX_TOOLS = ["search", "list_databases", "list_tables", "describe_table", "query_table", "fetch"]
EXPIRY_TEXT = {
    "search": SEARCH_DEADLINE,
    "list_databases": UPSTREAM_UNAVAILABLE,
    "list_tables": QUERY_TIMEOUT,
    "describe_table": QUERY_TIMEOUT,
    "query_table": QUERY_TIMEOUT,
    "fetch": QUERY_TIMEOUT,
}
PDPC = {"database": "pdpc", "table": "enforcement_decisions"}


def _ctx(tool: str):
    return SimpleNamespace(message=SimpleNamespace(name=tool))


def _drained(env) -> bool:
    limiter = env.limiter
    admission = limiter.search_admission
    return (
        limiter.in_flight_total == 0
        and limiter.queued_total == 0
        and admission.in_use == 0
        and admission.waiting == 0
        and env.upstream.in_flight == 0
    )


def _events(logs, name: str) -> list[dict]:
    return [e for e in logs if e.get("event") == name]


# ---------------------------------------------------------------------------
# The deadline layer on its own: what leaves it
# ---------------------------------------------------------------------------


def test_every_tool_has_a_deadline_and_the_defaults_are_coherent() -> None:
    assert {t.name for t in run_virtual(mcp.list_tools)} == set(SIX_TOOLS)
    for tool in SIX_TOOLS:
        assert config.tool_deadline_s(tool) > 0
    # Search: discovery + dispatch + merge reserve; the fan-out budget is unchanged.
    assert config.SEARCH_FAN_OUT_TIMEOUT_S == 2.0
    assert config.SEARCH_DISPATCH_TIMEOUT_S >= config.SEARCH_FAN_OUT_TIMEOUT_S
    assert config.tool_deadline_s("search") == pytest.approx(
        config.SEARCH_DISCOVERY_TIMEOUT_S
        + config.SEARCH_DISPATCH_TIMEOUT_S
        + config.SEARCH_MERGE_RESERVE_S
    )
    # Direct tools: above one upstream request's own ceiling (connect 1 s +
    # read 10 s), so a single-request call is never cut by the deadline.
    for tool in ("list_tables", "describe_table", "query_table", "fetch"):
        assert config.tool_deadline_s(tool) == config.TOOL_DEADLINE_S > 11.0
    # list_databases: above its probes' own 12 s ceiling.
    assert config.tool_deadline_s("list_databases") > 12.0


def test_deadline_sits_beneath_error_enrichment_and_above_the_work_class() -> None:
    order = [type(m) for m in mcp.middleware]
    at = order.index(DeadlineMiddleware)
    assert order.index(ErrorEnrichmentMiddleware) < at, "its error gets the request ID"
    assert at < order.index(UpstreamClassMiddleware), "it covers everything the handler does"
    assert order[-2:] == [DeadlineMiddleware, UpstreamClassMiddleware]


@pytest.mark.parametrize("tool", SIX_TOOLS)
def test_expiry_leaves_the_layer_as_a_catalogued_tool_error(tool) -> None:
    async def hang(_context):
        await asyncio.Event().wait()

    async def main():
        started = virtual_now()
        with capture_logs() as logs, pytest.raises(ToolError) as err:
            await DeadlineMiddleware().on_call_tool(_ctx(tool), hang)
        assert virtual_now() - started == pytest.approx(config.tool_deadline_s(tool))
        return err.value, logs

    exc, logs = run_virtual(main)
    assert type(exc) is ToolError, "not a TimeoutError, not a cancellation"
    assert str(exc) == EXPIRY_TEXT[tool]
    assert exc.__cause__ is None and exc.__context__ is None, "no chained timeout to leak"
    (event,) = _events(logs, "request_budget")
    assert event["tool"] == tool and event["outcome"] == "expired"
    assert event["budget_ms"] == event["elapsed_ms"] == int(config.tool_deadline_s(tool) * 1000)
    assert set(event) - {"event", "log_level"} == set(config.REQUEST_BUDGET_FIELDS) - {
        "request_id",
        "ip_prefix",
    }


def test_the_expiry_error_gets_the_request_id_from_the_enrichment_above() -> None:
    async def hang(_context):
        await asyncio.Event().wait()

    async def through_deadline(context):
        return await DeadlineMiddleware().on_call_tool(context, hang)

    async def main():
        structlog.contextvars.bind_contextvars(request_id="req-123")
        try:
            with pytest.raises(ToolError) as err:
                await ErrorEnrichmentMiddleware().on_call_tool(_ctx("fetch"), through_deadline)
        finally:
            structlog.contextvars.clear_contextvars()
        return str(err.value)

    assert run_virtual(main) == f"{QUERY_TIMEOUT} [request_id: req-123]"


def test_results_and_errors_of_a_call_that_finishes_in_time_pass_through() -> None:
    async def ok(_context):
        return "result"

    async def fails(_context):
        raise ToolError("not_found: No record found")

    async def main():
        with capture_logs() as logs:
            assert await DeadlineMiddleware().on_call_tool(_ctx("fetch"), ok) == "result"
            with pytest.raises(ToolError, match="^not_found: No record found$"):
                await DeadlineMiddleware().on_call_tool(_ctx("fetch"), fails)
        assert _events(logs, "request_budget") == [], "healthy calls add no event"
        assert deadline.current() is None

    run_virtual(main)


@pytest.mark.parametrize("tool", SIX_TOOLS)
def test_a_cancellation_from_outside_is_never_turned_into_an_error(tool) -> None:
    """Client disconnect: the call is cancelled, its cleanup runs, and the
    cancellation propagates — no error result, no `expired` event."""

    async def main():
        entered = asyncio.Event()
        cleaned = []

        async def handler(_context):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.append(True)

        with capture_logs() as logs:
            task = asyncio.ensure_future(DeadlineMiddleware().on_call_tool(_ctx(tool), handler))
            await entered.wait()
            await asyncio.sleep(1.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert cleaned == [True]
        assert _events(logs, "request_budget") == []

    run_virtual(main)


# ---------------------------------------------------------------------------
# Direct tools: expiry -> query_timeout, everything drained
# ---------------------------------------------------------------------------

_DIRECT_HANGS = {
    "query_table": (PDPC, ("pdpc", "enforcement_decisions", "other")),
    "describe_table": (PDPC, ("pdpc", "_zeeker_schemas", "other")),
    "list_tables": ({"database": "pdpc"}, (None, None, "metadata")),
}


@pytest.mark.parametrize("tool", sorted(_DIRECT_HANGS))
def test_direct_tool_cut_by_the_deadline_is_query_timeout_and_drains(tool) -> None:
    arguments, hung = _DIRECT_HANGS[tool]

    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            upstream.fail(*hung, "hang")
            started = virtual_now()
            with capture_logs() as logs:
                result = await env.client.call_tool(tool, arguments, raise_on_error=False)
            elapsed = virtual_now() - started
            return result, elapsed, logs, _drained(env), upstream.cancelled

    result, elapsed, logs, drained, cancelled = run_virtual(main)
    assert result.is_error and result.structured_content is None
    assert result.content[0].text == QUERY_TIMEOUT
    assert elapsed == pytest.approx(config.TOOL_DEADLINE_S)
    assert cancelled == 1, "the hung upstream request was cancelled"
    assert drained
    (event,) = _events(logs, "request_budget")
    assert (event["tool"], event["outcome"]) == (tool, "expired")
    (call,) = _events(logs, "tool_call")
    assert call["status"] == "error" and set(call) - {"event", "log_level"} <= set(
        config.LOG_FIELDS
    )


def test_fetch_cut_by_the_deadline_is_query_timeout() -> None:
    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            upstream.fail("pdpc", "enforcement_decisions", "other", "hang")
            result = await env.client.call_tool(
                "fetch",
                {**PDPC, "url": "https://example.test/decision"},
                raise_on_error=False,
            )
            return result, _drained(env)

    result, drained = run_virtual(main)
    assert result.is_error and result.content[0].text == QUERY_TIMEOUT
    assert drained


def test_direct_tool_inside_its_deadline_is_unchanged() -> None:
    """A slow but finishing lookup (9 s, under the 10 s upstream read
    ceiling) still succeeds: the deadline does not shorten it."""

    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            upstream._slow[("pdpc", "enforcement_decisions", "other")] = 9.0
            result = await env.client.call_tool("query_table", PDPC, raise_on_error=False)
            return result.is_error

    assert run_virtual(main) is False


# ---------------------------------------------------------------------------
# list_databases: its probes keep their own ceiling
# ---------------------------------------------------------------------------


def test_list_databases_probe_ceiling_still_fires_first_by_default() -> None:
    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            upstream.hang_summary("pdpc")
            started = virtual_now()
            result = await env.client.call_tool("list_databases", {}, raise_on_error=False)
            return result, virtual_now() - started, _drained(env)

    result, elapsed, drained = run_virtual(main)
    assert result.is_error
    assert result.content[0].text.startswith("upstream_unavailable: ")
    assert result.content[0].text != UPSTREAM_UNAVAILABLE, "the probe's own diagnostic, unchanged"
    assert elapsed == pytest.approx(12.0), "the probe ceiling, not the 13 s request deadline"
    assert drained


def test_list_databases_cut_by_a_shorter_request_deadline(monkeypatch) -> None:
    monkeypatch.setitem(config.TOOL_DEADLINES_S, "list_databases", 2.0)

    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            upstream.hang_summary("pdpc")
            started = virtual_now()
            result = await env.client.call_tool("list_databases", {}, raise_on_error=False)
            return result, virtual_now() - started, _drained(env)

    result, elapsed, drained = run_virtual(main)
    assert result.is_error and result.content[0].text == UPSTREAM_UNAVAILABLE
    assert elapsed == pytest.approx(2.0)
    assert drained


# ---------------------------------------------------------------------------
# Search: partial at the deadline, never a silent zero
# ---------------------------------------------------------------------------


async def _search(env, **arguments):
    return await env.client.call_tool(
        "search", {"query": "retention", **arguments}, raise_on_error=False
    )


def _gaps(result) -> dict[tuple[str, str], tuple[str, str, str]]:
    return {
        (t["table"], t["channel"]): (t["status"], t["reason"], t["next"])
        for t in result.structured_content["pagination"]["coverage"]["targets"]
        if t["status"] != "completed"
    }


def test_search_returns_what_completed_when_a_target_runs_out_of_time() -> None:
    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            upstream.fail("pdpc", "enforcement_decisions", "record", "hang")
            started = virtual_now()
            result = await _search(env, databases=["pdpc"], include_coverage=True)
            return result, virtual_now() - started, _drained(env)

    result, elapsed, drained = run_virtual(main)
    assert not result.is_error
    assert elapsed == pytest.approx(config.SEARCH_FAN_OUT_TIMEOUT_S), "the unchanged fan-out budget"
    coverage = result.structured_content["pagination"]["coverage"]
    assert coverage["query_status"] == "partial"
    assert _gaps(result) == {
        ("enforcement_decisions", "record"): ("failed", "deadline", "narrow_scope")
    }
    assert result.structured_content["data"], "the completed targets' rows are returned"
    assert drained


def test_a_tight_request_deadline_cuts_the_fan_out_and_still_returns_partial(monkeypatch) -> None:
    """The fan-out budget is min(its own 2.0 s, what the request deadline
    leaves after the merge reserve) — so the search answers INSIDE the
    request deadline with what it has, instead of being cut to an error."""
    monkeypatch.setitem(config.TOOL_DEADLINES_S, "search", 1.0)

    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            await _search(env, databases=["pdpc"])  # warm the metadata
            upstream.fail("pdpc", "enforcement_decisions", "record", "hang")
            started = virtual_now()
            with capture_logs() as logs:
                result = await _search(env, databases=["pdpc"], include_coverage=True)
            return result, virtual_now() - started, logs, _drained(env)

    result, elapsed, logs, drained = run_virtual(main)
    assert not result.is_error
    assert elapsed == pytest.approx(1.0 - config.SEARCH_MERGE_RESERVE_S)
    assert result.structured_content["pagination"]["coverage"]["query_status"] == "partial"
    assert _events(logs, "request_budget") == [], "it answered inside the deadline"
    assert drained


def test_search_with_no_target_completed_by_the_deadline_is_unavailable() -> None:
    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            for table in ("enforcement_decisions", "guidance_by_topic", "regulatory_guidance"):
                for channel in ("record", "passage"):
                    upstream.fail("pdpc", table, channel, "hang")
            result = await _search(env, databases=["pdpc"])
            return result, _drained(env)

    result, drained = run_virtual(main)
    assert result.is_error and result.content[0].text == SEARCH_UNAVAILABLE
    assert drained


def test_a_slow_summary_does_not_sink_the_search_or_delay_other_databases(monkeypatch) -> None:
    """Discovery reads the summaries in parallel inside its budget. The
    database whose summary is not there in time is skipped; the others run.
    A search that does not touch that database is not delayed at all."""
    monkeypatch.setattr(config, "SEARCH_DISCOVERY_TIMEOUT_S", 1.0)

    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            upstream.hang_summary("sglawwatch")
            started = virtual_now()
            both, other = await asyncio.gather(
                _search(env, databases=["sglawwatch", "pdpc"], include_coverage=True),
                _timed(_search(env, databases=["pdpc"], include_coverage=True)),
            )
            return both, virtual_now() - started, other

    both, elapsed, (other, other_elapsed) = run_virtual(main)
    assert not both.is_error and elapsed == pytest.approx(1.0)
    gaps = _gaps(both)
    assert gaps and set(gaps.values()) == {("skipped", "metadata_unavailable", "retry_later")}
    assert both.structured_content["data"], "pdpc still answered"
    assert not other.is_error and other_elapsed == 0.0
    assert other.structured_content["pagination"]["coverage"]["query_status"] == "complete"


async def _timed(awaitable):
    started = virtual_now()
    return await awaitable, virtual_now() - started


@pytest.mark.parametrize("state", ["cold", "expired"])
def test_a_summary_slower_than_the_discovery_budget_is_still_cached(state, monkeypatch) -> None:
    """The regression this guards: if the search that started the refresh
    cancelled it at its own deadline, a slow summary would never be cached
    and every search would lose that database. The refresh outlives its
    caller, so only the searches during the first read see the gap."""
    monkeypatch.setattr(config, "SEARCH_DISCOVERY_TIMEOUT_S", 1.0)

    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            if state == "expired":
                assert not (await _search(env, databases=["pdpc"])).is_error
                env.expire_summaries()
            upstream.slow_summary("pdpc", 3.0)
            upstream.reset_records()
            first = await _search(env, databases=["pdpc"])
            first_at = virtual_now()
            in_flight_direct = env.limiter.in_flight(DIRECT)
            await asyncio.sleep(2.5)  # the refresh lands at 3.0 s
            second = await _search(env, databases=["pdpc"], include_coverage=True)
            third = await _search(env, databases=["pdpc"], include_coverage=True)
            return first, first_at, in_flight_direct, second, third, upstream.summaries(), env

    first, first_at, in_flight_direct, second, third, summaries, env = run_virtual(main)
    assert first.is_error and first.content[0].text == SEARCH_UNAVAILABLE
    assert in_flight_direct == 1, "the shared refresh is still running, in the direct class"
    for later in (second, third):
        assert not later.is_error
        assert later.structured_content["pagination"]["coverage"]["query_status"] == "complete"
    assert summaries == ["pdpc"], "ONE upstream read served all three searches"
    assert _drained(env)


def test_a_hung_summary_refresh_is_released_at_its_own_ceiling(monkeypatch) -> None:
    """Drain: the refresh is not cancelled with its caller, so its one
    direct-class slot comes back when its own ceiling passes."""
    monkeypatch.setattr(config, "SEARCH_DISCOVERY_TIMEOUT_S", 1.0)

    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            upstream.hang_summary("pdpc")
            started = virtual_now()
            result = await _search(env, databases=["pdpc"])
            assert result.content[0].text == SEARCH_UNAVAILABLE
            assert env.limiter.in_flight_total == 1 and env.limiter.in_flight(DIRECT) == 1
            await asyncio.sleep(
                config.DATABASE_SUMMARY_REFRESH_TIMEOUT_S - (virtual_now() - started) + 0.01
            )
            return _drained(env), upstream.cancelled

    assert run_virtual(main) == (True, 1)


# ---------------------------------------------------------------------------
# Whole-search admission through the tool
# ---------------------------------------------------------------------------

ALL_SIX = {"databases": list(config.ALLOWED_DATABASES)}


def test_search_refused_admission_fails_explicitly_and_dispatches_nothing() -> None:
    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            assert not (await _search(env, **ALL_SIX)).is_error  # warm
            per_search = len(upstream.dispatched())
            upstream.reset_records()
            upstream.latency_s = 0.5
            with capture_logs() as logs:
                results = await asyncio.gather(
                    *(_timed(_search(env, **ALL_SIX)) for _ in range(30))
                )
            return results, per_search, len(upstream.dispatched()), logs, _drained(env), env

    results, per_search, dispatched, logs, drained, env = run_virtual(main)
    ok = [(r, t) for r, t in results if not r.is_error]
    shed = [(r, t) for r, t in results if r.is_error]
    assert ok and shed
    assert {r.content[0].text for r, _ in shed} == {SEARCH_SHED}
    assert all(r.structured_content is None for r, _ in shed)
    # Fail early: refused after one upstream round trip (the first evidence
    # of the pace), not after waiting out the whole dispatch budget.
    assert max(t for _, t in shed) == pytest.approx(0.5)
    # Every admitted search completed in full; a refused one dispatched nothing.
    assert all(r.structured_content["pagination"]["failed_tables"] == 0 for r, _ in ok)
    assert dispatched == per_search * len(ok)
    assert max(t for _, t in ok) < config.SEARCH_DISPATCH_TIMEOUT_S
    assert len(ok) == 10, "two at a time, 0.5 s each, while a whole search still fits in 3.0 s"
    assert drained
    assert env.limiter.search_admission.peak_in_use <= env.limiter.search_max

    events = _events(logs, "request_budget")
    fields = set(config.REQUEST_BUDGET_FIELDS) - {"request_id", "ip_prefix"}
    assert all(set(e) - {"event", "log_level"} == fields for e in events)
    assert [e["outcome"] for e in events].count("shed") == len(shed)
    queued = [e for e in events if e["outcome"] == "queued"]
    assert len(queued) == len(ok) - 2, "the first two fit at once and log nothing"
    assert all(e["admission_weight"] == per_search for e in events)
    assert all(e["admission_wait_ms"] > 0 for e in queued)
    assert all(e["budget_ms"] == int(config.SEARCH_DEADLINE_S * 1000) for e in events)
    assert "retention" not in str(events)


def test_an_uncontended_search_logs_no_budget_event_and_waits_for_nothing() -> None:
    async def main():
        upstream = CatalogUpstream(latency_s=0.2)
        async with catalog_env(upstream) as env:
            with capture_logs() as logs:
                started = virtual_now()
                result = await _search(env)
                elapsed = virtual_now() - started
            admission = env.limiter.search_admission
            return (
                result,
                elapsed,
                logs,
                admission.admitted,
                admission.shed,
                upstream.peak_in_flight,
                sorted(seen.kind for seen in upstream.seen),
            )

    result, elapsed, logs, admitted, shed, peak, kinds = run_virtual(main)
    assert not result.is_error
    # Upstream work, cold: one summary per database in scope and one request
    # per target — no per-table schema or metadata call.
    assert kinds == ["record"] * 7 + ["summary"] * 3
    # Cold: one round for the summaries, then every target in ONE wave.
    assert elapsed == pytest.approx(0.4)
    assert (admitted, shed) == (1, 0)
    assert peak == len(result.structured_content["pagination"]["upstream_total_hits"])
    assert _events(logs, "request_budget") == []
    assert _events(logs, "upstream_admission") == [], "no target queued for a slot"


def test_a_call_that_needs_no_upstream_request_touches_nothing() -> None:
    """The deadline layer itself makes no upstream request and takes no
    slot or permit: a call rejected before any upstream work leaves the
    limiter and the admission untouched."""

    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            with capture_logs() as logs:
                result = await _search(env, collections=["no-such-collection"])
            limiter = env.limiter
            return (
                result,
                logs,
                upstream.seen,
                limiter.peak_in_flight,
                limiter.search_admission.admitted,
                limiter.search_admission.peak_in_use,
            )

    result, logs, seen, peak, admitted, peak_permits = run_virtual(main)
    assert result.is_error and result.content[0].text.startswith("invalid_query: ")
    assert seen == [] and (peak, admitted, peak_permits) == (0, 0, 0)
    assert _events(logs, "request_budget") == []


# ---------------------------------------------------------------------------
# Cancel and drain
# ---------------------------------------------------------------------------


def _server_call(tool: str, arguments: dict) -> asyncio.Task:
    """The tool call as the server runs it (full middleware chain), in a
    task the test can cancel — what a client disconnect does."""
    return asyncio.ensure_future(mcp.call_tool(tool, arguments))


def test_cancelled_while_waiting_for_admission_releases_cleanly() -> None:
    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            await _search(env, **ALL_SIX)  # warm
            upstream.reset_records()
            upstream.gate = asyncio.Event()  # hold every upstream request
            admission = env.limiter.search_admission
            arguments = {"query": "retention", **ALL_SIX}
            running = [_server_call("search", arguments) for _ in range(2)]
            await asyncio.sleep(0.1)
            waiting = [_server_call("search", arguments) for _ in range(3)]
            await asyncio.sleep(0.1)
            assert admission.waiting == 3 and admission.in_use > 0
            held = env.limiter.in_flight_total
            with capture_logs() as logs:
                waiting[0].cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiting[0]
            assert admission.waiting == 2, "it left the queue"
            assert env.limiter.in_flight_total == held, "it never held a slot"
            assert _events(logs, "request_budget") == [], "cancelled, not shed or expired"
            running[0].cancel()  # a search that holds permits and slots
            with pytest.raises(asyncio.CancelledError):
                await running[0]
            await asyncio.sleep(0)
            assert admission.waiting == 1, "its permits went to the next in line"
            upstream.gate.set()
            done = await asyncio.gather(running[1], *waiting[1:], return_exceptions=True)
            assert not any(isinstance(r, BaseException) for r in done)
            return _drained(env), upstream.cancelled

    drained, cancelled = run_virtual(main)
    assert drained
    assert cancelled > 0, "the cancelled search's in-flight upstream requests were cancelled"


def test_cancelled_while_queued_for_a_slot_releases_cleanly() -> None:
    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            await env.client.call_tool("query_table", PDPC)  # warm
            upstream.reset_records()
            upstream.gate = asyncio.Event()
            limiter = env.limiter
            calls = [_server_call("query_table", PDPC) for _ in range(limiter.total + 5)]
            await asyncio.sleep(0.1)
            assert limiter.in_flight_total == limiter.total and limiter.queued(DIRECT) == 5
            calls[-1].cancel()  # one that is queued for a slot
            with pytest.raises(asyncio.CancelledError):
                await calls[-1]
            assert limiter.queued(DIRECT) == 4 and limiter.in_flight_total == limiter.total
            calls[0].cancel()  # one that holds a slot
            with pytest.raises(asyncio.CancelledError):
                await calls[0]
            await asyncio.sleep(0)
            assert limiter.queued(DIRECT) == 3, "its slot went to the next in line"
            upstream.gate.set()
            done = await asyncio.gather(*calls[1:-1], return_exceptions=True)
            assert not any(isinstance(r, BaseException) for r in done)
            return _drained(env), upstream.cancelled

    assert run_virtual(main) == (True, 1)


def test_deadline_expiry_under_a_full_limiter_drains_every_counter(monkeypatch) -> None:
    """Direct lookups queued behind a hung upstream: each is cut at its own
    deadline with query_timeout, queued or in flight, and nothing is left."""
    monkeypatch.setattr(config, "TOOL_DEADLINE_S", 2.0)

    async def main():
        upstream = CatalogUpstream()
        async with catalog_env(upstream) as env:
            await env.client.call_tool("query_table", PDPC)  # warm
            upstream.fail("pdpc", "enforcement_decisions", "other", "hang")
            results = await asyncio.gather(
                *(
                    env.client.call_tool("query_table", PDPC, raise_on_error=False)
                    for _ in range(env.limiter.total + 10)
                )
            )
            return results, virtual_now(), _drained(env), env.limiter.peak_in_flight

    results, _, drained, peak = run_virtual(main)
    assert {r.content[0].text for r in results} == {QUERY_TIMEOUT}
    assert drained and peak == config.UPSTREAM_MAX_CONCURRENCY
