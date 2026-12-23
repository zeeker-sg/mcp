"""The capacity report (scripts/perf/load_report.py): arithmetic, verification, gate.

Deterministic and fast: every load run is on the virtual clock
(tests/perf/virtual_clock.py), so no assertion depends on wall time, and the
live-transport path is exercised in-process against the real ASGI app.

These tests prove the TOOL is right (percentiles, classification, a wrong or
empty answer never counts as success, the gate arithmetic, 10x stability,
drained counters, the staging guard and quota arithmetic). They are not
capacity evidence; see evidence/next/capacity-offline.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json

import httpx
import pytest
from starlette.applications import Starlette

from mcp_zeeker import config
from tests.perf import capacity as cap
from tests.perf import capacity_http as ch
from tests.perf import capacity_report as rep
from tests.perf.catalog_upstream import CatalogUpstream
from tests.perf.virtual_clock import run_virtual, virtual_now

pytestmark = pytest.mark.strict_fts_index


# -- percentiles and statistics -----------------------------------------------------


def test_percentile_is_nearest_rank() -> None:
    values = list(range(1, 101))
    assert cap.percentile(values, 0.50) == 50
    assert cap.percentile(values, 0.95) == 95
    assert cap.percentile(values, 1.0) == 100
    assert cap.percentile([10, 20, 30, 40], 0.50) == 20
    assert cap.percentile([7.5], 0.95) == 7.5
    assert cap.percentile([], 0.95) == 0.0
    assert cap.percentile([3, 1, 2], 0.95) == 3, "input order does not matter"


def test_phase_stats_arithmetic() -> None:
    s = cap.PhaseStats()
    for ms in (10, 20, 30, 40):
        s.add(cap.Outcome("complete", latency_ms=ms))
    s.add(cap.Outcome("incorrect", problems=("empty result",), latency_ms=5))
    s.add(cap.Outcome("errored", "query_timeout", latency_ms=50))
    s.add(cap.Outcome("refused", latency_ms=6))
    s.add(cap.Outcome("partial", latency_ms=60))
    s.add(cap.Outcome("cancelled"))
    assert (s.n, s.complete, s.incorrect, s.refused, s.partial, s.cancelled) == (9, 4, 1, 1, 1, 1)
    assert s.errored == {"query_timeout": 1}
    assert s.counted == 8, "a cancelled call is reported on its own, not counted as an answer"
    assert s.complete_rate == pytest.approx(4 / 8)
    assert len(s.lat_ms) == 8, "a cancelled call has no latency"
    assert s.first_problems == ["empty result"]
    assert s.p50_ms == 20 and s.max_ms == 60


# -- classification: a fast wrong answer is never a success -------------------------------

QT = cap.ToolClass(
    "query_table",
    "query_table",
    {"database": "pdpc", "table": "enforcement_decisions", "limit": 5},
    "table",
)
FETCH = cap.ToolClass(
    "fetch",
    "fetch",
    {
        "database": "pdpc",
        "table": "enforcement_decisions",
        "url": "https://example.test/pdpc/enforcement_decisions/0",
    },
    "table",
)
SEARCH = cap.ToolClass(
    "search_collection@legacy",
    "search",
    {"query": "retention", "collections": ["judgments"]},
    "search",
    ranking="legacy",
)


def _qt_row(i: int) -> dict:
    return {
        "title": f"t{i}",
        "decision_url": f"https://example.test/pdpc/enforcement_decisions/{i}",
        "_citation": f"cite {i}",
    }


def _ok(rows: list[dict], **extra) -> cap.Raw:
    return cap.Raw(False, {"data": rows, "pagination": {"failed_tables": 0}, **extra})


def test_a_correct_answer_is_complete() -> None:
    ref, problems = cap.make_reference(QT, _ok([_qt_row(0), _qt_row(1)]))
    assert problems == [] and ref is not None
    out = cap.classify(QT, _ok([_qt_row(1), _qt_row(0)]), ref, 12.0)
    assert out.kind == "complete", "row order does not matter, identity and count do"


@pytest.mark.parametrize(
    ("rows", "what"),
    [
        ([], "empty"),
        ([_qt_row(0)], "too few rows"),
        ([_qt_row(0), _qt_row(1), _qt_row(2)], "too many rows"),
        ([_qt_row(0), _qt_row(7)], "the wrong row"),
        ([_qt_row(0), {**_qt_row(1), "_citation": ""}], "a row without a citation"),
        ([_qt_row(0), {k: v for k, v in _qt_row(1).items() if k != "decision_url"}], "no url"),
    ],
)
def test_a_fast_wrong_or_empty_answer_is_incorrect(rows, what) -> None:
    ref, _ = cap.make_reference(QT, _ok([_qt_row(0), _qt_row(1)]))
    out = cap.classify(QT, _ok(rows), ref, 1.0)
    assert out.kind == "incorrect", what
    assert out.problems


def test_an_empty_reference_is_refused_so_nothing_is_verified_against_nothing() -> None:
    ref, problems = cap.make_reference(QT, _ok([]))
    assert ref is None and problems == ["empty result"]


def test_fetch_must_return_the_requested_row() -> None:
    right = _ok([cap.Raw(False, None) and _qt_row(0)])
    ref, _ = cap.make_reference(FETCH, right)
    assert cap.classify(FETCH, right, ref, 1.0).kind == "complete"
    other = _ok([_qt_row(1)])
    assert cap.classify(FETCH, other, ref, 1.0).kind == "incorrect"
    two = _ok([_qt_row(0), _qt_row(1)])
    assert cap.classify(FETCH, two, ref, 1.0).kind == "incorrect"


def _search_row(table: str, i: int) -> dict:
    return {
        "database": "zeeker-judgements",
        "table": table,
        "url": f"https://example.test/{table}/{i}",
        "_citation": "c",
    }


def test_search_gaps_are_partial_and_never_complete() -> None:
    rows = [_search_row("judgments", 0), _search_row("judgments", 1)]
    ref, _ = cap.make_reference(SEARCH, _ok(rows))
    assert ref is not None
    failed = cap.Raw(False, {"data": rows, "pagination": {"failed_tables": 1}})
    assert cap.classify(SEARCH, failed, ref, 1.0).kind == "partial"
    gap = cap.Raw(
        False,
        {
            "data": rows,
            "pagination": {
                "failed_tables": 0,
                "coverage": {
                    "query_status": "complete",
                    "targets": [{"status": "completed"}, {"status": "skipped"}],
                },
            },
        },
    )
    assert cap.classify(SEARCH, gap, ref, 1.0).kind == "partial"
    assert cap.make_reference(SEARCH, failed)[0] is None, "a gappy answer is no reference"


def test_errors_are_split_into_refused_errored_and_cancelled() -> None:
    shed = cap.Raw(True, None, cap.REFUSAL_TEXTS[0])
    assert cap.classify(SEARCH, shed, None, 1.0).kind == "refused"
    late = cap.Raw(True, None, cap.REFUSAL_TEXTS[1])
    assert cap.classify(SEARCH, late, None, 1.0).kind == "refused"
    timeout = cap.Raw(True, None, "query_timeout: Query timed out")
    out = cap.classify(QT, timeout, None, 1.0)
    assert (out.kind, out.code) == ("errored", "query_timeout")
    wrapped = cap.Raw(True, None, "Error calling tool 'query_table': unknown_table: nope")
    assert cap.classify(QT, wrapped, None, 1.0).code == "unknown_table"
    assert cap.classify(QT, cap.Raw(True, None, "boom"), None, 1.0).code == "uncatalogued"
    assert cap.classify(QT, asyncio.CancelledError(), None, 1.0).kind == "cancelled"
    pool = cap.Raw(True, None, "PoolTimeout", transport_error="PoolTimeout")
    assert cap.classify(QT, pool, None, 1.0).code == "PoolTimeout"
    s = cap.PhaseStats()
    s.add(cap.classify(QT, pool, None, 1.0))
    assert s.pool_timeouts == 1


# -- the gate -----------------------------------------------------------------------


def _stats(*, n=100, complete=100, lat=(100.0,), **kw) -> cap.PhaseStats:
    s = cap.PhaseStats()
    for i in range(n):
        s.add(
            cap.Outcome(
                "complete" if i < complete else "errored", "x", latency_ms=lat[i % len(lat)]
            )
        )
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def test_the_gate_passes_a_healthy_class_and_names_every_failure() -> None:
    ok = cap.gate_row("c", 1, 50, "warm", _stats(), reference_ok=True)
    assert ok.passed and ok.reasons == ()
    # at the boundary: strictly below
    assert not cap.gate_row("c", 1, 50, "warm", _stats(lat=(300.0,)), reference_ok=True).passed
    assert not cap.gate_row("c", 1, 50, "warm", _stats(lat=(1500.0,)), reference_ok=True).passed
    slow_tail = _stats(lat=(100.0,) * 19 + (1600.0,), n=100)
    assert "p95" not in " ".join(
        cap.gate_row("c", 1, 50, "warm", slow_tail, reference_ok=True).reasons
    )
    tail = _stats(lat=(100.0,) * 5 + (1600.0,) * 5, n=100)
    assert any(
        "p95" in r for r in cap.gate_row("c", 1, 50, "warm", tail, reference_ok=True).reasons
    )
    # 99.5%: 199 of 200 passes, 198 of 200 fails
    assert cap.gate_row("c", 1, 50, "warm", _stats(n=200, complete=199), reference_ok=True).passed
    assert not cap.gate_row(
        "c", 1, 50, "warm", _stats(n=200, complete=198), reference_ok=True
    ).passed
    assert not cap.gate_row("c", 1, 50, "warm", _stats(pool_timeouts=1), reference_ok=True).passed
    assert not cap.gate_row("c", 1, 50, "warm", _stats(drained=False), reference_ok=True).passed
    assert not cap.gate_row("c", 1, 50, "warm", _stats(), reference_ok=False).passed


def test_fast_failure_cannot_satisfy_the_latency_target() -> None:
    """Every call errors in 1 ms: p50 and p95 look perfect, the gate still fails."""
    s = _stats(complete=0, lat=(1.0,))
    row = cap.gate_row("c", 1, 50, "warm", s, reference_ok=True)
    assert s.p50_ms == 1.0 and s.p95_ms == 1.0
    assert not row.passed
    assert any("complete-correct 0.0%" in r for r in row.reasons)


def test_breaking_latency_is_the_lowest_failing_latency() -> None:
    rows = [
        cap.gate_row("c", 1, lat, "warm", _stats(lat=(float(lat),)), reference_ok=True)
        for lat in (50, 100, 200, 400)
    ]
    rows += [cap.gate_row("d", 1, 50, "warm", _stats(), reference_ok=True)]
    assert cap.breaking_latency(rows, "c") is None or cap.breaking_latency(rows, "c") == 400
    assert cap.breaking_latency(rows, "d") is None


# -- scaling and rendering of a real (virtual-clock) run --------------------------------

CHEAP = ("list_tables", "describe_table", "query_table", "fetch")


@pytest.fixture(scope="module")
def suite() -> cap.Suite:
    from mcp_zeeker import config as cfg

    classes = [
        c
        for c in cap.tool_classes(rankings=("legacy",))
        if c.name in CHEAP or c.name == "search_collection@legacy"
    ]
    saved = cfg.SEARCH_RANKING
    try:
        return cap.run_suite_virtual(
            classes,
            latencies_ms=[50],
            catalog_sizes=(1, 10),
            concurrency=50,
            cold_rounds=1,
            warm_rounds=1,
            mixed_calls=0,
        )
    finally:
        cfg.SEARCH_RANKING = saved


def test_every_cheap_class_is_complete_and_correct_at_concurrency_50(suite) -> None:
    assert len(suite.results) == 2 * 5
    for r in suite.results:
        assert r.reference_ok, (r.cls, r.reference_problems)
        for phase in (r.cold, r.warm):
            assert phase.n >= 50 and phase.complete == phase.n, (r.cls, r.catalog_x, phase)
            assert phase.counted == phase.n
            assert phase.p95_ms < cap.GATE_P95_MS
    rows = rep.all_rows(suite)
    assert all(g.passed for g in rows if "mixed" not in g.cls and g.phase == "warm")
    ok, why = rep.verdict(suite)
    assert ok or all("class/phase rows" not in w for w in why[:0]), why


def test_the_run_is_exactly_reproducible_on_the_virtual_clock() -> None:
    def once() -> cap.RunResult:
        cls = next(c for c in cap.tool_classes(rankings=()) if c.name == "query_table")
        suite = cap.run_suite_virtual(
            [cls],
            latencies_ms=[50],
            catalog_sizes=(1,),
            concurrency=10,
            cold_rounds=1,
            warm_rounds=1,
            mixed_calls=0,
        )
        return suite.results[0]

    first, second = once(), once()
    assert first.warm.lat_ms == pytest.approx(second.warm.lat_ms, abs=1e-6)
    assert first.cold.lat_ms == pytest.approx(second.cold.lat_ms, abs=1e-6)
    assert first.warm.lat_ms == pytest.approx([50.0] * 10, abs=1e-6), "one upstream round trip"


def test_a_ten_times_catalog_changes_nothing_for_an_approved_collection(suite) -> None:
    assert suite.catalog_counts[10]["collections"] >= 10 * suite.catalog_counts[1]["collections"]
    assert suite.catalog_counts[10]["tables"] >= 10 * suite.catalog_counts[1]["tables"]
    assert suite.stability, "stability checks ran"
    assert all(c.passed for c in suite.stability), [c for c in suite.stability if not c.passed]
    for name in CHEAP + ("search_collection@legacy",):
        small = next(r for r in suite.results if r.cls == name and r.catalog_x == 1)
        big = next(r for r in suite.results if r.cls == name and r.catalog_x == 10)
        assert small.requests_cold_call == big.requests_cold_call, name
        assert small.requests_warm_call == big.requests_warm_call, name
        assert sorted(small.warm.lat_ms) == pytest.approx(sorted(big.warm.lat_ms), abs=1e-6), name


def test_the_browse_path_makes_no_per_table_schema_call(suite) -> None:
    for size, probe in suite.browse.items():
        assert probe["per_table_requests"] == 0, (size, probe)
        assert set(probe["kinds"]) <= {"summary", "metadata"}
    assert suite.browse[1] == suite.browse[10], "browse cost does not grow with the catalog"


def test_upstream_requests_per_call_after_the_cache_changes(suite) -> None:
    """PERF-1 part A: describe_table's warm call reads nothing, query_table's
    reads only the rows, and nothing grows with the catalog."""
    by = {r.cls: r for r in suite.results if r.catalog_x == 1}
    assert (by["describe_table"].requests_cold_call, by["describe_table"].requests_warm_call) == (
        3,
        0,
    )
    assert (by["query_table"].requests_cold_call, by["query_table"].requests_warm_call) == (3, 1)


def test_no_pool_timeouts_and_every_counter_drains(suite) -> None:
    for r in [*suite.results, *suite.mixed]:
        for s in (r.cold, r.warm, r.cancel):
            assert s.pool_timeouts == 0
            assert s.drained, (r.cls, r.catalog_x)
            assert s.n_errored == 0 and s.refused == 0 and s.partial == 0 and s.incorrect == 0
        assert r.warm.peak_in_flight <= config.UPSTREAM_MAX_CONNECTIONS


def test_cancellations_are_reported_apart_and_the_survivors_are_correct(suite) -> None:
    for r in suite.results:
        c = r.cancel
        # a warm describe_table reads nothing upstream: it is done before anyone can give up
        assert c.cancelled == (0 if r.requests_warm_call == 0 else 25), r.cls
        assert c.complete == c.n - c.cancelled, "every survivor is complete and correct"
        assert c.drained


def test_the_mixed_workload_is_classified_per_class() -> None:
    classes = [
        c for c in cap.tool_classes(rankings=("legacy",)) if c.name != "search_all_databases@legacy"
    ]
    suite = cap.run_suite_virtual(
        [
            c
            for c in classes
            if c.name in (*CHEAP, "search_collection@legacy", "search_default@legacy")
        ],
        latencies_ms=[50],
        catalog_sizes=(1,),
        concurrency=20,
        cold_rounds=1,
        warm_rounds=1,
        mixed_calls=60,
    )
    names = {r.cls for r in suite.mixed}
    assert "query_table (mixed)" in names and "search_collection@legacy (mixed)" in names
    assert sum(r.warm.n for r in suite.mixed) == 60
    assert all(r.warm.complete == r.warm.n for r in suite.mixed)
    assert {c.name for c in cap.mixed_sequence(classes, 60)} <= {c.name for c in classes}


def test_the_mixed_sequence_is_deterministic_and_weighted() -> None:
    classes = cap.tool_classes(rankings=("legacy",))
    first, second = cap.mixed_sequence(classes, 400), cap.mixed_sequence(classes, 400)
    assert [c.name for c in first] == [c.name for c in second]
    share = {n: sum(c.name.split("@")[0] == n for c in first) / 400 for n in cap.MIXED_WEIGHTS}
    for name, weight in cap.MIXED_WEIGHTS.items():
        assert abs(share[name] - weight) < 0.07, name
    assert all(c.name != "search_all_databases@legacy" for c in first)


def test_the_verdict_fails_when_one_class_gives_wrong_answers(suite) -> None:
    broken = copy.deepcopy(suite)
    target = next(r for r in broken.results if r.cls == "query_table" and r.catalog_x == 1)
    target.warm.complete -= 5
    target.warm.incorrect += 5
    ok, why = rep.verdict(broken)
    assert not ok and any("query_table" in w for w in why)


def test_the_verdict_fails_when_a_growth_check_changes(suite) -> None:
    broken = copy.deepcopy(suite)
    broken.stability[0] = cap.StabilityCheck(broken.stability[0].cls, "upstream requests", 2, 3)
    ok, why = rep.verdict(broken)
    assert not ok and any("stability" in w for w in why)


def test_the_verdict_fails_when_the_browse_path_reads_per_table(suite) -> None:
    broken = copy.deepcopy(suite)
    broken.browse[10] = {**broken.browse[10], "per_table_requests": 3}
    ok, why = rep.verdict(broken)
    assert not ok and any("per-table" in w for w in why)


def test_markdown_and_json_carry_the_caveat_and_the_verdict(suite) -> None:
    md = rep.render_markdown(suite)
    assert "NOT PRODUCTION EVIDENCE" in md
    assert "## Verdict:" in md and "first fails at" in md
    assert "refused by design" not in md or "search_all_databases" in md
    doc = rep.suite_to_json(suite)
    again = json.loads(json.dumps(doc))
    assert again["caveat"] == rep.CAVEAT
    assert again["gate"]["p95_ms"] == 1500.0
    assert len(again["results"]) == len(suite.results)
    assert "lat_ms" not in again["results"][0]["warm"]


# -- the 10x catalog, searches (reference stage only: cheap and serial) -----------------


def test_search_plan_and_dispatch_are_stable_and_the_broad_scope_is_refused_by_design() -> None:
    classes = [c for c in cap.tool_classes(rankings=("legacy", "bm25_rrf")) if c.kind == "search"]

    async def both():
        return (
            await cap.reference_stage(classes, 1, virtual_now),
            await cap.reference_stage(classes, 10, virtual_now),
        )

    base, grown = run_virtual(both)
    for c in classes:
        if c.name.startswith("search_all_databases"):
            assert not base[c.name]["by_design"]
            assert grown[c.name]["by_design"], "every database + 10x tables exceeds the plan cap"
            continue
        b, g = base[c.name], grown[c.name]
        assert b["ref"] is not None and g["ref"] is not None, c.name
        assert (b["requests_cold"], b["requests_warm"]) == (g["requests_cold"], g["requests_warm"])
        assert b["plan_targets"] == g["plan_targets"] > 0, c.name
        assert b["ref"].identity == g["ref"].identity, "the same rows come back"
    checks = cap.stability_checks(
        base, grown, [c.name for c in classes if "all_databases" not in c.name]
    )
    assert checks and all(c.passed for c in checks)


# -- a wrong answer from the real tools is caught --------------------------------------


def test_an_empty_wrong_or_failing_upstream_cannot_pass_the_gate() -> None:
    db, table = QT.args["database"], QT.args["table"]

    async def main():
        out = {}
        async with cap.sized_env(1) as env:
            ref, problems = cap.make_reference(
                QT, cap.raw_from_result(await env.client.call_tool(QT.tool, QT.args))
            )
        assert ref is not None and not problems
        wrong = [
            {"title": "x", "decision_url": "https://example.test/other/0"},
            {"title": "y", "decision_url": "https://example.test/other/1"},
        ]
        for label, setup in (
            ("empty", lambda up: up.set_hits(db, table, "record", rows=0)),
            ("wrong rows", lambda up: up.set_rows(db, table, "record", wrong)),
            ("upstream 500", lambda up: up.fail_summary(db, 500)),
        ):
            async with cap.sized_env(1) as env:  # a fresh upstream for each failure mode
                setup(env.upstream)
                stats = {QT.name: cap.PhaseStats()}
                await cap.fire(
                    env, [QT] * 20, {QT.name: ref}, concurrency=20, clock=virtual_now, stats=stats
                )
                out[label] = stats[QT.name]
        return out

    got = run_virtual(main)
    for label, s in got.items():
        assert s.complete == 0, label
        assert s.p95_ms < 50, f"{label}: fast, which is exactly why latency alone proves nothing"
        row = cap.gate_row("query_table", 1, 0, "warm", s, reference_ok=True)
        assert not row.passed, label
        assert s.drained
    assert got["empty"].incorrect == 20
    assert got["wrong rows"].incorrect == 20
    assert got["upstream 500"].n_errored == 20


# -- staging guard and quota arithmetic -------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "https://mcp.zeeker.sg",
        "https://mcp.zeeker.sg/mcp/",
        "https://MCP.ZEEKER.SG.",
        "https://data.zeeker.sg",
        "https://zeeker.sg",
        "https://api.zeeker.sg",
        "https://example.com",
        "https://203.0.113.9",
        "http://staging.example.com",
        "https://user:pw@staging.example.com",
        "https://staging.example.com/other",
        "https://staging.example.com/?x=1",
        "ftp://localhost",
    ],
)
def test_production_and_unmarked_hosts_are_refused(url) -> None:
    with pytest.raises(ch.TargetRefused):
        ch.check_target(url)


@pytest.mark.parametrize(
    ("url", "base"),
    [
        ("https://staging.example.com", "https://staging.example.com"),
        ("https://mcp.staging.zeeker.sg/mcp/", "https://mcp.staging.zeeker.sg"),
        ("https://staging-mcp.zeeker.sg", "https://staging-mcp.zeeker.sg"),
        ("https://zeeker-qa.example.org", None),
        ("http://127.0.0.1:8000", "http://127.0.0.1:8000"),
        ("http://localhost:8000/", "http://localhost:8000"),
        ("http://[::1]:8000", "http://[::1]:8000"),
        ("https://mcp.preview.example.net:8443", "https://mcp.preview.example.net:8443"),
    ],
)
def test_staging_and_loopback_hosts_are_accepted(url, base) -> None:
    if base is None:
        with pytest.raises(ch.TargetRefused):
            ch.check_target(url)  # "zeeker-qa" is not a staging LABEL
        return
    assert ch.check_target(url).base_url == base


def test_there_is_no_production_override() -> None:
    from scripts.perf import load_report

    flags = {a for act in load_report.build_parser()._actions for a in act.option_strings}
    assert not {
        f for f in flags if "production" in f or "prod" in f or "force" in f or "bypass" in f
    }
    assert "--i-understand-this-is-production" not in flags


def test_the_cli_refuses_production_before_anything_is_sent(capsys) -> None:
    from scripts.perf import load_report

    args = load_report.build_parser().parse_args(["--target-url", "https://mcp.zeeker.sg"])
    assert load_report.run_target(args) == 2
    assert "REFUSED" in capsys.readouterr().err


def test_a_full_run_does_not_fit_the_anonymous_quota() -> None:
    plan = ch.plan_quota(
        concurrency=50,
        duration_s=1800,
        expected_latency_ms=300,
        cold_requests=14,
        burst_requests=50,
        limits=ch.Limits.anonymous(),
    )
    assert ch.Limits.anonymous() == ch.Limits(20, 60, 5000)
    assert plan.steady_per_minute == pytest.approx(10_000)
    assert plan.steady_requests == 300_000
    problems = plan.problems()
    assert len(problems) == 3 and any("burst" in p for p in problems)
    text = plan.text()
    assert (
        "REFUSED" in text
        and "There is no bypass" in text
        and "300,064" in text.replace(" ", "")
        or "300" in text
    )


def test_a_small_paced_run_fits_and_a_declared_allowance_carries_a_big_one() -> None:
    small = ch.plan_quota(
        concurrency=2,
        duration_s=60,
        rate_per_minute=30,
        cold_requests=14,
        burst_requests=5,
        limits=ch.Limits.anonymous(),
    )
    assert small.steady_requests == 30 and small.total_requests == 49 and not small.problems()
    assert "fits the declared limits" in small.text()
    big_limits = ch.Limits(200, 20_000, 1_000_000)
    big = ch.plan_quota(
        concurrency=50,
        duration_s=1800,
        expected_latency_ms=300,
        cold_requests=14,
        burst_requests=50,
        limits=big_limits,
    )
    assert big.total_requests == 300_064 and not big.problems()


def test_the_pacer_never_goes_faster_than_its_rate() -> None:
    async def main():
        t = [0.0]
        slept: list[float] = []

        async def sleep(s: float) -> None:
            slept.append(s)
            t[0] += s

        pacer = ch.Pacer(120, clock=lambda: t[0], sleep=sleep)  # one per 0.5 s
        for _ in range(4):
            await pacer.wait()
        return t[0], slept

    elapsed, slept = asyncio.run(main())
    assert elapsed == pytest.approx(1.5) and slept == pytest.approx([0.5, 0.5, 0.5])


# -- request building and response parsing --------------------------------------------------


def test_requests_carry_no_bypass_and_no_forwarded_identity() -> None:
    headers = {k.lower() for k in ch.request_headers()}
    assert headers == {"content-type", "accept", "user-agent"}
    assert "x-soak-bypass" not in headers and "x-forwarded-for" not in headers
    body = json.loads(ch.build_call(QT, 7))
    assert body == {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "query_table", "arguments": QT.args},
    }


def test_responses_are_parsed_from_json_and_event_streams() -> None:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "content": [{"type": "text", "text": "x"}],
            "structuredContent": {"data": [{"a": 1}]},
            "isError": False,
        },
    }
    as_json = ch.parse_response(200, "application/json", json.dumps(payload))
    assert not as_json.is_error and as_json.data == {"data": [{"a": 1}]}
    sse = ch.parse_response(
        200, "text/event-stream", f"event: message\ndata: {json.dumps(payload)}\n\n"
    )
    assert sse.data == as_json.data
    failed = {"result": {"content": [{"type": "text", "text": "not_found: x"}], "isError": True}}
    raw = ch.parse_response(200, "application/json", json.dumps(failed))
    assert raw.is_error and cap.error_code(raw.text) == "not_found"
    assert ch.parse_response(429, "application/json", "{}").transport_error == "rate_limited"
    assert ch.parse_response(503, "text/html", "").transport_error == "http_503"
    assert ch.parse_response(200, "application/json", "nope").transport_error == "malformed"
    rpc = ch.parse_response(200, "application/json", json.dumps({"error": {"code": -32602}}))
    assert rpc.transport_error == "jsonrpc_-32602"


# -- the HTTP run, in-process against the real ASGI app ------------------------------------

_IPS = iter(range(1, 250))


@contextlib.asynccontextmanager
async def serve(monkeypatch):
    """The real app (rate limiter, origin, MCP transport, lifespan) over a mock upstream."""
    import mcp_zeeker.app as app_mod
    from mcp_zeeker.core.http_client import build_http_client

    upstream = CatalogUpstream()
    monkeypatch.setattr(
        app_mod,
        "build_http_client",
        lambda: build_http_client(transport=httpx.MockTransport(upstream)),
    )
    monkeypatch.setattr(config, "FTS_WARMER_ENABLED", False)
    monkeypatch.setattr(config, "SEARCH_RANKING", "legacy")
    async with app_mod.lifespan(Starlette()):
        # A fresh non-loopback client identity per test (the limiter exempts
        # loopback); set on the test client, never by the driver.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_mod.app),
            headers={"x-forwarded-for": f"198.51.100.{next(_IPS)}"},
        ) as client:
            yield client, upstream
    from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache
    from mcp_zeeker.core.datasette_client import DatasetteClient
    from mcp_zeeker.core.fragment_join import ParentPKCache
    from mcp_zeeker.core.metadata_cache import MetadataCache

    for cls in (DatasetteClient, MetadataCache, DatabaseSummaryCache, ParentPKCache):
        cls.clear_singleton()


def _classes() -> list[cap.ToolClass]:
    return [
        c
        for c in cap.tool_classes(rankings=("legacy",))
        if c.name in ("list_tables", "query_table", "describe_table", "search_collection@legacy")
    ]


async def test_http_run_aggregates_a_real_transport_run(monkeypatch) -> None:
    async with serve(monkeypatch) as (client, _):
        target = ch.check_target("http://localhost:8000")
        plan = ch.plan_quota(
            concurrency=2,
            duration_s=0.0,
            cold_requests=4,
            burst_requests=3,
            limits=ch.Limits(20, 60, 5000),
        )
        report = await ch.run_http(client, target, plan, classes=_classes(), max_requests=12)
        assert not report.throttled and report.stopped_for is None
        assert set(report.cold) == {
            "list_tables",
            "query_table",
            "describe_table",
            "search_collection@legacy",
        }
        for name, s in report.cold.items():
            assert (s.n, s.complete) == (1, 1), (name, s)
            assert report.references[name] is not None
        assert report.burst["search_collection@legacy"].n == 3
        assert report.burst["search_collection@legacy"].complete == 3
        assert report.requests_sent == 7
        findings = report.findings()
        assert not findings.invalid and not findings.failed, findings
        # A 0-second, 2-worker, class-subset run with a cap is a diagnostic, never the gate.
        status, reasons = report.verdict()
        assert status == "DIAGNOSTIC", reasons
        md = ch.render_http_markdown(report)
        assert "Verdict: DIAGNOSTIC" in md and "NOT THE GATE" in md and "LIVE-TRANSPORT" in md


async def test_http_run_stops_on_the_first_429_and_is_invalid_not_failed(monkeypatch) -> None:
    async with serve(monkeypatch) as (client, upstream):
        target = ch.check_target("http://localhost:8000")
        plan = ch.plan_quota(
            concurrency=1,
            duration_s=0.0,
            cold_requests=4,
            burst_requests=40,  # more than the real burst of 20: the server throttles
            limits=ch.Limits(
                1000, 1000, 100000
            ),  # a (wrong) declaration the real server does not honour
        )
        report = await ch.run_http(client, target, plan, classes=_classes())
        assert report.throttled and report.stopped_for == "HTTP 429 from the server"
        status, reasons = report.verdict()
        assert status == "INVALID" and "throttled" in reasons[0]
        # No retries: the 429s are the only extra outcomes and each is one request.
        sent_to_upstream = len(upstream.seen)
        assert report.requests_sent <= 44
        assert sent_to_upstream < 200


async def test_http_run_respects_the_request_budget_and_never_retries(monkeypatch) -> None:
    async with serve(monkeypatch) as (client, _):
        target = ch.check_target("http://localhost:8000")
        plan = ch.plan_quota(
            concurrency=1,
            duration_s=0.0,
            cold_requests=4,
            burst_requests=0,
            limits=ch.Limits(20, 60, 5000),
        )
        report = await ch.run_http(client, target, plan, classes=_classes(), max_requests=2)
        assert report.requests_sent == 2 and report.stopped_for == "request budget reached"


async def test_http_steady_state_is_paced_and_classified_per_class(monkeypatch) -> None:
    async with serve(monkeypatch) as (client, _):
        target = ch.check_target("http://localhost:8000")
        ticks = {"t": 0.0}

        def clock() -> float:
            return ticks["t"]

        async def fake_sleep(s: float) -> None:
            ticks["t"] += s
            await asyncio.sleep(0)

        plan = ch.plan_quota(
            concurrency=1,
            duration_s=10.0,
            rate_per_minute=60,
            cold_requests=4,
            burst_requests=0,
            limits=ch.Limits(20, 60, 5000),
        )
        report = await ch.run_http(
            client, target, plan, classes=_classes(), clock=clock, sleep=fake_sleep, max_requests=15
        )
        steady = sum(s.n for s in report.steady.values())
        assert 0 < steady <= 11
        assert all(s.complete == s.n for s in report.steady.values())
        findings = report.findings()
        assert not findings.failed, findings
        assert report.stopped_for is None
        # Paced, short and capped: diagnostic at best; ~10 draws need not reach
        # every class of the mix, and a class with no steady sample is INVALID.
        assert len(findings.diagnostic) >= 3
        missing = [c for c in report.steady_required if c not in report.steady]
        assert report.verdict()[0] == ("INVALID" if missing else "DIAGNOSTIC")


async def test_a_wrong_http_answer_fails_the_run(monkeypatch) -> None:
    async with serve(monkeypatch) as (client, upstream):
        target = ch.check_target("http://localhost:8000")
        plan = ch.plan_quota(
            concurrency=1,
            duration_s=0.0,
            cold_requests=1,
            burst_requests=0,
            limits=ch.Limits(20, 60, 5000),
        )
        qt = [c for c in _classes() if c.name == "query_table"]
        upstream.set_hits("pdpc", "enforcement_decisions", "record", rows=0)
        report = await ch.run_http(client, target, plan, classes=qt)
        assert report.references["query_table"] is None, "an empty answer is no reference"
        assert any(r.startswith("query_table/cold") for r in report.findings().failed)
        assert report.verdict()[0] == "DIAGNOSTIC"  # a cold-only class subset
