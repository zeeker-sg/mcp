"""Second review of the capacity harness (PR #64): R05, R13, R14, R15, and two
gaps disclosed in the first round (the burst note, a subset of classes).

Each test states the invariant it enforces in its docstring. Everything runs
offline: the in-memory MCP client, the real ASGI app over `httpx.ASGITransport`
(no port), the virtual clock, synthetic responses.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import io
import itertools
import json
import math
import time

import httpx
import pytest
from starlette.applications import Starlette

from mcp_zeeker import config
from mcp_zeeker.core.search_plan import ScopeProblem
from mcp_zeeker.core.visibility import _INVALID_SCOPE_MESSAGES
from tests.perf import capacity as cap
from tests.perf import capacity_http as ch
from tests.perf import capacity_report as rep
from tests.perf.catalog_upstream import CatalogUpstream, catalog_env
from tests.perf.virtual_clock import run_virtual, virtual_now

pytestmark = pytest.mark.strict_fts_index

RANKINGS = ["legacy", "bm25", "bm25_rrf"]
TARGET = ch.check_target("http://localhost:8000")
BIG = ch.Limits(1_000, 10_000_000, 10_000_000)
TOO_BROAD = _INVALID_SCOPE_MESSAGES[ScopeProblem.TOO_BROAD]
BLANK = "invalid_query: query syntax not supported"
OTHER_SCOPE = [m for p, m in _INVALID_SCOPE_MESSAGES.items() if p is not ScopeProblem.TOO_BROAD]


@pytest.fixture(autouse=True)
def _restore_logging():
    """`load_report.run_in_process` silences logging for the process (its
    `_quiet_logs`); undo that after each test so later log assertions still see
    their events. Loggers are not cached while these tests run: a lazy logger
    first used under the silenced config would otherwise keep it for good."""
    import logging

    import structlog

    old, level = structlog.get_config(), logging.root.manager.disable
    structlog.configure(cache_logger_on_first_use=False)
    yield
    structlog.configure(**old)
    logging.disable(level)


def _search(name: str, ranking: str = "legacy", query: str = cap.DEFAULT_QUERY) -> cap.ToolClass:
    return next(
        c
        for c in cap.tool_classes(rankings=(ranking,), query=query)
        if c.name.split("@")[0] == name
    )


# =====================================================================================
# R05: one scope-rejection rule for both runners
# =====================================================================================


@pytest.mark.parametrize("ranking", RANKINGS)
def test_only_the_all_databases_scope_at_a_grown_catalog_is_over_the_cap(ranking) -> None:
    """Invariant: a refusal is expected only where the server's own planner
    really exceeds the cap: the all-databases scope at 10x, in every ranking
    mode; never at 1x, never for a narrower scope."""
    for name in ("search_default", "search_collection", "search_widest"):
        for size in (1, 10):
            assert cap.expected_refusal(_search(name, ranking), size) is None, (name, size)
    alldb = _search("search_all_databases", ranking)
    assert cap.expected_refusal(alldb, 1) is None
    assert cap.expected_refusal(alldb, None) is None, "an undeclared size exempts nothing"
    assert cap.expected_refusal(alldb, 10) == TOO_BROAD


def _err(text: str, **kw) -> cap.Raw:
    return cap.Raw(True, None, text, **kw)


@pytest.mark.parametrize(
    ("label", "cls_name", "size", "raw", "exempt"),
    [
        (
            "the over-cap literal, all-databases, 10x",
            "search_all_databases",
            10,
            _err(TOO_BROAD),
            True,
        ),
        (
            "same, with the client's tool-error prefix",
            "search_all_databases",
            10,
            _err(f"Error calling tool 'search': {TOO_BROAD}"),
            True,
        ),
        (
            "same, with the HTTP request-ID suffix",
            "search_all_databases",
            10,
            _err(f"{TOO_BROAD} [request_id: 17e26b4e657042e3]"),
            True,
        ),
        (
            "the over-cap literal with trailing text",
            "search_all_databases",
            10,
            _err(f"{TOO_BROAD} and more"),
            False,
        ),
        ("the over-cap literal at 1x", "search_all_databases", 1, _err(TOO_BROAD), False),
        (
            "the over-cap literal, undeclared size",
            "search_all_databases",
            None,
            _err(TOO_BROAD),
            False,
        ),
        (
            "the over-cap literal on the widest collection scope",
            "search_widest",
            10,
            _err(TOO_BROAD),
            False,
        ),
        ("a blank query's invalid_query at 10x", "search_all_databases", 10, _err(BLANK), False),
        ("a blank query's invalid_query at 1x", "search_default", 1, _err(BLANK), False),
        ("capacity busy", "search_all_databases", 10, _err(cap.REFUSAL_TEXTS[0]), False),
        ("dispatch deadline", "search_all_databases", 10, _err(cap.REFUSAL_TEXTS[1]), False),
        (
            "the over-cap text as a transport error",
            "search_all_databases",
            10,
            _err(TOO_BROAD, transport_error="http_500"),
            False,
        ),
        ("an answer", "search_all_databases", 10, cap.Raw(False, {"data": []}), False),
        ("an exception", "search_all_databases", 10, RuntimeError("x"), False),
    ]
    + [
        (f"another scope literal {i}", "search_all_databases", 10, _err(m), False)
        for i, m in enumerate(OTHER_SCOPE)
    ],
)
def test_the_shared_refusal_rule(label, cls_name, size, raw, exempt) -> None:
    """Invariant (R05): a response is "refused by design" only when it is the one
    expected refusal: the over-cap scope literal, for the all-databases search,
    at a catalog size where the cap really is exceeded. Every other refusal is
    measured and fails its class."""
    assert cap.is_refused_by_design(_search(cls_name), raw, size) is exempt, label


@pytest.mark.parametrize("text", cap.REFUSAL_TEXTS)
def test_a_capacity_refusal_over_http_is_still_a_refusal(text) -> None:
    """The HTTP transport appends ` [request_id: <hex>]` to tool errors: the
    capacity refusals are classified the same over both transports (and are
    never complete)."""
    raw = _err(f"{text} [request_id: 0123abcd]")
    assert cap.classify(_search("search_default"), raw, None, 1.0).kind == "refused"


def test_the_reviewers_blank_query_run_no_longer_passes(capsys) -> None:
    """Invariant (R05): a blank query's `invalid_query` at 1x is a failure of
    every search class, never "refused by design"; the run exits non-zero.
    The reviewer's command, verbatim (it used to exit 0 with Verdict: PASS)."""
    from scripts.perf import load_report

    argv = "--virtual --quiet --latencies-ms 20 --catalog-sizes 1 --rankings legacy --query"
    a = load_report.build_parser().parse_args([*argv.split(), " "])
    code = load_report.run_in_process(a)
    out = capsys.readouterr().out
    assert code == 1
    assert "refused by design" not in out
    assert "## Verdict: FAIL" in out
    for name in ("search_default", "search_collection", "search_widest", "search_all_databases"):
        assert f"{name}@legacy" in out.split("## Verdict: FAIL", 1)[1], name


@pytest.mark.parametrize("ranking", RANKINGS)
@pytest.mark.parametrize("size", [1, 10])
def test_a_blank_query_is_never_exempt_in_the_reference_stage(ranking, size) -> None:
    """Invariant (R05): siblings of the reviewer's case. Blank query, every
    search scope, every ranking mode, 1x and 10x: no class is by design, each
    has no reference, and the problem names the error code (never the query)."""
    classes = [c for c in cap.tool_classes(rankings=(ranking,), query="  ") if c.kind == "search"]
    got = run_virtual(lambda: cap.reference_stage(classes, size, virtual_now))
    for c in classes:
        entry = got[c.name]
        assert not entry["by_design"], c.name
        assert entry["ref"] is None, c.name
        assert entry["problems"] == ["the reference call was refused (invalid_query)"], c.name


def test_the_cap_is_judged_on_the_reviewed_catalog_grown_once(monkeypatch) -> None:
    """Invariant (R05): "the cap really is exceeded" is asked of the reviewed
    catalog grown to the size, even inside a sized environment (whose
    `config.CATALOG` is already the grown one): never of a catalog grown twice."""
    seen: list[tuple[int, int]] = []
    real = cap.grow_catalog

    def spy(base, multiplier):
        seen.append((len(base.tables), multiplier))
        return real(base, multiplier)

    monkeypatch.setattr(cap, "grow_catalog", spy)
    alldb = _search("search_all_databases")
    run_virtual(lambda: cap.reference_stage([alldb], 10, virtual_now))
    reviewed = len(cap.REVIEWED_CATALOG.tables)
    assert seen and all(n == reviewed for n, _ in seen), seen


def test_a_by_design_flag_outside_the_over_cap_scope_fails_the_verdict() -> None:
    """Invariant (R05, defence in depth): the verdict exempts no refusal that is
    not the over-cap scope at a grown catalog, whatever the runner recorded."""
    s = cap.PhaseStats()
    r = cap.RunResult(
        "search_default@legacy", "search", "legacy", 1, 20.0, s, s, s, True, [], True,
        0, 0, None, None, None, 0,
    )  # fmt: skip
    suite = cap.Suite("virtual", 50, [20.0], [1], results=[r])
    ok, why = rep.verdict(suite)
    assert not ok and any("refusals exempted outside" in w for w in why), why


# -- the HTTP runner, against the real app at 1x and at 10x ----------------------------

_IPS = itertools.count(1)


@contextlib.asynccontextmanager
async def serve_sized(monkeypatch, multiplier: int):
    """The real app (rate limiter, origin, MCP transport, lifespan) over a mock
    upstream on the catalog grown to `multiplier` (the in-process 10x fixture)."""
    import mcp_zeeker.app as app_mod
    from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache
    from mcp_zeeker.core.datasette_client import DatasetteClient
    from mcp_zeeker.core.fragment_join import ParentPKCache
    from mcp_zeeker.core.http_client import build_http_client
    from mcp_zeeker.core.metadata_cache import MetadataCache

    grown, installs = cap.grow_catalog(config.CATALOG, multiplier)
    upstream = CatalogUpstream()
    installs(upstream)
    monkeypatch.setattr(config, "CATALOG", grown)
    monkeypatch.setattr(
        app_mod,
        "build_http_client",
        lambda: build_http_client(transport=httpx.MockTransport(upstream)),
    )
    monkeypatch.setattr(config, "FTS_WARMER_ENABLED", False)
    monkeypatch.setattr(config, "SEARCH_RANKING", "legacy")
    try:
        async with app_mod.lifespan(Starlette()):
            # A fresh non-loopback identity per test, set on the TEST client (the
            # limiter exempts loopback), never by the driver under test.
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_mod.app),
                headers={"x-forwarded-for": f"203.0.113.{next(_IPS)}"},
            ) as client:
                yield client, upstream
    finally:
        for c in (DatasetteClient, MetadataCache, DatabaseSummaryCache, ParentPKCache):
            c.clear_singleton()


def _cold_plan(n: int = 12) -> ch.QuotaPlan:
    return ch.plan_quota(
        concurrency=1, duration_s=0.0, cold_requests=n, burst_requests=0, limits=BIG
    )


def _http_run(monkeypatch, fixture_x: int, declared_x: int | None, query: str = "retention"):
    async def main():
        async with serve_sized(monkeypatch, fixture_x) as (client, _):
            return await ch.run_http(
                client, TARGET, _cold_plan(), catalog_x=declared_x, query=query, fresh_server=True
            )

    return asyncio.run(main())


ALLDB = "search_all_databases@legacy"


def test_http_accepts_the_expected_scope_cap_response_against_the_10x_fixture(monkeypatch):
    """Invariant (R05): over HTTP, against the 10x fixture declared as 10x, the
    all-databases search's over-cap refusal is the one by-design refusal: it is
    shown as such, kept out of the gate rows, and every other class still has a
    valid reference. (Before: every HTTP run was labelled 1x and this response
    was rejected as a bad reference.)"""
    report = _http_run(monkeypatch, 10, 10)
    assert report.catalog_x == 10
    assert report.refused_by_design == (ALLDB,)
    assert report.reference_problems[ALLDB] == []
    assert report.cold[ALLDB].refused == 1 and report.cold[ALLDB].n_errored == 0
    others = [n for n in report.requested_classes if n != ALLDB]
    assert all(report.references[n] is not None for n in others), report.reference_problems
    findings = report.findings()
    assert not findings.failed and not findings.invalid, findings
    assert {r.catalog_x for r in report.gate_rows()} == {10}
    assert ALLDB not in {r.cls for r in report.gate_rows()}
    md = ch.render_http_markdown(report)
    assert "(declared): x10" in md and f"| {ALLDB} | cold |" in md
    assert "refused by design |" in md


def test_http_the_same_refusal_declared_as_1x_fails(monkeypatch):
    """Invariant (R05): at a declared 1x no refusal is exempt: the over-cap
    response fails its class."""
    report = _http_run(monkeypatch, 10, 1)
    assert report.refused_by_design == ()
    assert report.references[ALLDB] is None
    assert any(f.startswith(f"{ALLDB}/cold") for f in report.findings().failed)


def test_http_an_answer_where_the_refusal_was_expected_fails(monkeypatch):
    """Invariant (R05): a run declared 10x against a server that answers the
    all-databases scope (the cap not enforced, or a 1x instance) fails."""
    report = _http_run(monkeypatch, 1, 10)
    assert report.references[ALLDB] is None
    assert report.reference_problems[ALLDB] == [
        "expected the over-cap scope refusal, got an answer"
    ]
    assert any(f.startswith(f"{ALLDB}/cold") for f in report.findings().failed)


def test_http_an_undeclared_catalog_size_cannot_pass(monkeypatch):
    """Invariant (R05): the HTTP runner no longer labels every run 1x: an
    undeclared size exempts nothing and leaves the verdict short of PASS."""
    report = _http_run(monkeypatch, 1, None)
    assert report.catalog_x is None
    assert any(
        "catalog size of the target was not declared" in u for u in report.run_findings().unknown
    )
    assert {r.catalog_x for r in report.gate_rows()} == {0}
    assert "NOT DECLARED" in ch.render_http_markdown(report)


@pytest.mark.parametrize("size", [1, 10])
def test_http_a_blank_query_fails_every_search_class(monkeypatch, size):
    """Invariant (R05): over HTTP too, a blank query fails every search class at
    1x and at 10x (the all-databases class included: its text is not the
    over-cap literal)."""
    report = _http_run(monkeypatch, size, size, query=" ")
    assert report.refused_by_design == ()
    failed = report.findings().failed
    for n in report.requested_classes:
        if n.startswith("search_"):
            assert report.references[n] is None, n
            assert any(f.startswith(f"{n}/cold") for f in failed), n


def test_the_cli_requires_a_declared_catalog_size_for_a_live_run(monkeypatch, capsys):
    """Invariant (R05): a --target-url run must declare its catalog size; a dry
    run (nothing sent) need not."""
    from scripts.perf import load_report

    async def must_not_run(*args, **kwargs):
        raise AssertionError("ran without a declared catalog size")

    monkeypatch.setattr(ch, "run_http", must_not_run)
    argv = ["--target-url", "https://staging.example.com", "--cold-only", "--concurrency", "1"]
    assert load_report.run_target(load_report.build_parser().parse_args(argv)) == 2
    assert "--catalog-size is required" in capsys.readouterr().err
    dry = load_report.build_parser().parse_args([*argv, "--dry-run"])
    assert load_report.run_target(dry) == 0
    with pytest.raises(SystemExit):
        load_report.build_parser().parse_args([*argv, "--catalog-size", "3"])


# =====================================================================================
# R15: distinct evidence may share a URL
# =====================================================================================


def _wire_upstream() -> CatalogUpstream:
    from tests.core.evidence_fusion_scenarios import WIRE_ROWS

    up = CatalogUpstream(rows=0)
    for (db, t, channel), rows in WIRE_ROWS.items():
        up.set_rows(db, t, channel, rows)
    return up


def _wire_raw(monkeypatch, ranking: str) -> cap.Raw:
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)

    async def main():
        async with catalog_env(_wire_upstream()) as env:
            res = await env.client.call_tool(
                "search", {"query": cap.DEFAULT_QUERY, "limit": 20}, raise_on_error=False
            )
            return cap.raw_from_result(res)

    return asyncio.run(main())


def _default_search(ranking: str) -> cap.ToolClass:
    return cap.ToolClass(
        "search_default", "search", {"query": cap.DEFAULT_QUERY, "limit": 20}, "search", ranking
    )


@pytest.mark.parametrize("ranking", RANKINGS)
def test_the_source_separation_fixture_is_accepted(monkeypatch, ranking) -> None:
    """Invariant (R15): the capacity checker's duplicate is the search
    contract's: two rows are the same hit only if equal in every caller-visible
    field but the score. The seven-row source-separation fixture (a judgment, a
    case summary and an issue at one URL; a commentary and the judgment it links
    to) is accepted as a reference and as an answer, in every ranking mode."""
    from tests.core.evidence_fusion_scenarios import U_JUDGMENT

    raw = _wire_raw(monkeypatch, ranking)
    rows = raw.data["data"]
    if ranking == "bm25_rrf":
        assert len(rows) == 7
        assert len({r["url"] for r in rows}) < len(rows), "distinct evidence shares a URL"
        assert {(r["database"], r["table"]) for r in rows if r["url"] == U_JUDGMENT} == {
            ("sg-law-cookies", "cookies"),
            ("sg-law-cookies", "judgment_issues"),
            ("zeeker-judgements", "judgments"),
        }
    cls = _default_search(ranking)
    ref, problems = cap.make_reference(cls, raw)
    assert problems == [] and ref is not None
    assert ref.count == len(rows)
    assert cap.check(cls, raw, ref) == []
    assert cap.classify(cls, raw, ref, 1.0).kind == "complete"


def test_a_true_duplicate_is_still_rejected(monkeypatch) -> None:
    """Invariant (R15), the control: the same hit twice (identical but for the
    score) is a duplicate."""
    raw = _wire_raw(monkeypatch, "bm25_rrf")
    rows = raw.data["data"]
    twin = {**rows[0], "_score": 0.123, "_fused_score": 0.456}
    dup = cap.Raw(False, {**raw.data, "data": [*rows, twin]})
    cls = _default_search("bm25_rrf")
    ref, problems = cap.make_reference(cls, dup)
    assert ref is None and problems == ["duplicate search rows"]
    good, _ = cap.make_reference(cls, raw)
    assert "duplicate search rows" in cap.check(cls, dup, good)


def test_two_records_of_one_table_sharing_a_url_are_two_hits(monkeypatch) -> None:
    """Invariant (R15): neither URL nor (database, table, URL) is a hit's
    identity: two different records of the same table at one URL (the shape
    lane S's R02 change allows) are accepted, and the expected-row identity
    tells one such row from two."""
    raw = _wire_raw(monkeypatch, "bm25_rrf")
    rows = raw.data["data"]
    other = {**rows[0], "title": f"{rows[0].get('title')} (second record)"}
    two = cap.Raw(False, {**raw.data, "data": [*rows, other]})
    cls = _default_search("bm25_rrf")
    ref, problems = cap.make_reference(cls, two)
    assert problems == [] and ref is not None and ref.count == len(rows) + 1
    swapped = cap.Raw(False, {**raw.data, "data": [*rows, {**rows[0]}]})  # a true duplicate
    assert "duplicate search rows" in cap.check(cls, swapped, ref)
    one_less = cap.check(cls, cap.Raw(False, {**raw.data, "data": rows}), ref)
    assert "row identity differs from the expected rows" in one_less, one_less
    assert any(p.startswith("row count") for p in one_less), one_less


# =====================================================================================
# R14: the staging runner honours its duration and its pace
# =====================================================================================

LT = next(c for c in cap.tool_classes(rankings=()) if c.name == "list_tables")
SC = next(c for c in cap.tool_classes(rankings=("legacy",)) if c.name.startswith("search_coll"))
ANSWERS = {
    LT.name: cap.Raw(False, {"data": [{"name": "t"}]}),
    SC.name: cap.Raw(
        False,
        {
            "data": [
                {"url": "https://example.test/a", "_citation": "c", "database": "d", "table": "t"}
            ],
            "pagination": {},
        },
    ),
}
LT_ANSWER = ANSWERS[LT.name]
PACED_CLASSES = [LT, SC]
N_COLD = len(PACED_CLASSES)
CALL_S = 0.25


class TimedServer:
    """A stand-in for `_post` on the virtual clock: records the send time of
    every call, takes CALL_S, answers a valid answer per class (or a forced one)."""

    def __init__(self, forced: dict[int, cap.Raw] | None = None) -> None:
        self.sent: list[float] = []
        self.forced = forced or {}

    async def __call__(self, client, target, cls, rid):
        self.sent.append(virtual_now())
        n = len(self.sent)
        await asyncio.sleep(CALL_S)
        return self.forced.get(n, ANSWERS[cls.name])


def _paced_run(monkeypatch, server: TimedServer, **plan_kw) -> tuple[ch.HttpReport, ch.QuotaPlan]:
    plan = ch.plan_quota(cold_requests=N_COLD, limits=BIG, **plan_kw)
    monkeypatch.setattr(ch, "_post", server)
    report = run_virtual(
        lambda: ch.run_http(
            None,
            TARGET,
            plan,
            classes=PACED_CLASSES,
            clock=virtual_now,
            fresh_server=True,
            catalog_x=1,
        )
    )
    return report, plan


def test_the_reviewers_case_sends_no_more_than_planned_and_nothing_after_the_window(
    monkeypatch,
) -> None:
    """Invariant (R14): in a paced steady state, sent <= planned and the last
    send <= the deadline, whatever the number of workers. The reviewer's case:
    a 1 s window, 1 call per minute, 50 workers, no burst (it planned ~10 and
    sent 60 over ~3,000 simulated seconds)."""
    server = TimedServer()
    report, plan = _paced_run(
        monkeypatch, server, concurrency=50, duration_s=1.0, rate_per_minute=1, burst_requests=0
    )
    steady = sum(s.n for s in report.steady.values())
    assert plan.steady_requests == 1
    assert steady <= plan.steady_requests
    assert report.requests_sent <= plan.total_requests
    start = server.sent[N_COLD - 1] + CALL_S  # the serial cold calls, then the window
    assert all(t < start + plan.duration_s for t in server.sent[N_COLD:]), server.sent
    assert report.steady_elapsed_s == pytest.approx(plan.duration_s)
    assert not report.run_findings().invalid, report.run_findings()


@pytest.mark.parametrize(
    ("label", "plan_kw"),
    [
        ("burst on", dict(concurrency=50, duration_s=1.0, rate_per_minute=1, burst_requests=5)),
        (
            "more workers than the rate allows",
            dict(concurrency=50, duration_s=30.0, rate_per_minute=6, burst_requests=0),
        ),
        (
            "one worker, rate 60/min",
            dict(concurrency=1, duration_s=10.0, rate_per_minute=60, burst_requests=0),
        ),
        (
            "rate not a whole number of slots",
            dict(concurrency=7, duration_s=10.0, rate_per_minute=45, burst_requests=3),
        ),
        (
            "a very high rate",
            dict(concurrency=50, duration_s=2.0, rate_per_minute=1e9, burst_requests=0),
        ),
        (
            "unpaced closed loop",
            dict(concurrency=5, duration_s=3.0, rate_per_minute=None, burst_requests=2),
        ),
    ],
)
def test_paced_and_unpaced_siblings(monkeypatch, label, plan_kw) -> None:
    """Invariant (R14): no steady send at or after the deadline, ever; paced:
    steady sends <= the plan's steady requests (the rate's allowance), and the
    whole run <= the plan; the steady phase lasts its window (not INVALID for
    being short); the burst is sent in full when asked for."""
    server = TimedServer()
    report, plan = _paced_run(monkeypatch, server, **plan_kw)
    steady = sum(s.n for s in report.steady.values())
    start = server.sent[N_COLD - 1] + CALL_S
    end = start + plan.duration_s
    steady_times = server.sent[N_COLD : N_COLD + steady]
    assert steady_times and all(t < end for t in steady_times), (label, steady_times[-3:], end)
    if plan.rate_per_minute is not None:
        assert steady <= plan.steady_requests, label
        assert report.requests_sent <= plan.total_requests, label
    assert report.burst_sent == plan.burst_requests, label
    assert report.steady_elapsed_s >= plan.duration_s - 1e-9, label
    assert not report.run_findings().invalid, (label, report.run_findings())


def test_a_stop_interrupts_a_pending_paced_wait(monkeypatch) -> None:
    """Invariant (R14): a stop (here: the server's first 429) wakes a worker
    waiting for its paced slot at once; nothing is sent after it."""
    throttled = cap.Raw(True, None, "x", transport_error="rate_limited")
    server = TimedServer(forced={N_COLD + 1: throttled})
    report, plan = _paced_run(
        monkeypatch, server, concurrency=2, duration_s=600.0, rate_per_minute=1, burst_requests=0
    )
    assert report.throttled
    assert len(server.sent) == N_COLD + 1  # the cold calls and the throttled steady call
    assert report.steady_elapsed_s < 1.0, "the second worker's 60 s wait was interrupted"


class _FakeClock:
    """A hand-driven clock and a sleep that advances it (optionally overshooting)."""

    def __init__(self, overshoot: float = 0.0) -> None:
        self.now = 0.0
        self.overshoot = overshoot

    def __call__(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.now += max(delay, 0.0) + self.overshoot


def test_the_pacer_reserves_no_slot_at_or_after_the_deadline() -> None:
    """Invariant (R14), the pacer alone: with an allowance far larger than the
    window holds, no slot is handed out at or after the deadline (each guard is
    tested on its own, not only through the other guards of `run_http`)."""
    clock = _FakeClock()
    pacer = ch.Pacer(60, clock=clock, sleep=clock.sleep, deadline=3.0, budget=1_000)
    slots = [pacer.reserve() for _ in range(5)]
    assert slots == [0.0, 1.0, 2.0, None, None]
    assert pacer.reserved == 3


def test_the_pacer_never_exceeds_its_budget() -> None:
    """Invariant (R14), the pacer alone: a paced pacer with no deadline hands
    out at most `budget` slots."""
    clock = _FakeClock()
    pacer = ch.Pacer(1e6, clock=clock, sleep=clock.sleep, budget=2)
    assert [pacer.reserve() is not None for _ in range(4)] == [True, True, False, False]


def test_the_pacer_reads_the_clock_again_after_its_wait() -> None:
    """Invariant (R14), the pacer alone: a wait that wakes at or after the
    deadline (a late wake-up) does not let the caller send."""
    clock = _FakeClock(overshoot=5.0)
    pacer = ch.Pacer(60, clock=clock, sleep=clock.sleep, deadline=3.0, budget=10)

    async def main() -> list[bool]:
        return [await pacer.wait() for _ in range(2)]

    # The first slot is immediate (no wait); the second wakes 5 s late, at 6 s.
    assert asyncio.run(main()) == [True, False]


@pytest.mark.parametrize("rate", [0, 0.0, -1, math.nan, math.inf, -math.inf])
def test_a_non_positive_or_non_finite_rate_is_refused(rate) -> None:
    """Invariant (R14): zero, negative, NaN and infinite rates are argument
    errors in the library and on the command line, never "no pacing"."""
    with pytest.raises(ch.BadRate):
        ch.plan_quota(
            concurrency=1, duration_s=1, rate_per_minute=rate, cold_requests=1,
            burst_requests=0, limits=BIG,
        )  # fmt: skip
    with pytest.raises(ch.BadRate):
        ch.Pacer(rate)
    from scripts.perf import load_report

    with pytest.raises(SystemExit) as exc:
        load_report.build_parser().parse_args(["--rate-per-minute", str(rate)])
    assert exc.value.code == 2


@pytest.mark.parametrize("duration", ["nan", "inf", "-1"])
def test_a_non_finite_or_negative_duration_is_refused(duration) -> None:
    """Invariant (R14): the steady window is a finite number of seconds >= 0."""
    from scripts.perf import load_report

    with pytest.raises(SystemExit) as exc:
        load_report.build_parser().parse_args(["--duration", duration])
    assert exc.value.code == 2
    with pytest.raises(ch.BadRate):
        ch.plan_quota(
            concurrency=1, duration_s=float(duration), cold_requests=1, burst_requests=0,
            limits=BIG,
        )  # fmt: skip


# =====================================================================================
# R13: one upstream pool timeout counts as one; no telemetry is unknown
# =====================================================================================


class PoolTimeoutOn(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport, *, path_part: str, times: int) -> None:
        self.inner, self.path_part, self.left = inner, path_part, times

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.left and self.path_part in request.url.path:
            self.left -= 1
            raise httpx.PoolTimeout("no connection")
        return await self.inner.handle_async_request(request)


def _server_log_with_timeouts(monkeypatch, times: int) -> tuple[list[str], float, float]:
    """The server's own log lines, rendered by `core/logging.py`'s real
    processor chain, while the real upstream client hits `times` pool timeouts
    (and serves one ordinary request)."""
    import structlog

    from mcp_zeeker.core import http_client as hc
    from mcp_zeeker.core import logging as zlog
    from mcp_zeeker.core.datasette_client import DatasetteClient, QueryTimeoutError

    old = structlog.get_config()
    buf = io.StringIO()
    try:
        zlog.configure_logging()
        structlog.configure(
            logger_factory=structlog.PrintLoggerFactory(file=buf), cache_logger_on_first_use=False
        )
        monkeypatch.setattr(hc, "logger", structlog.get_logger())

        async def main():
            inner = httpx.MockTransport(lambda r: httpx.Response(200, json={"tables": []}))
            inject = PoolTimeoutOn(inner, path_part="pdpc", times=times)
            async with hc.build_http_client(transport=inject) as http:
                dc = DatasetteClient(http)
                for _ in range(times):
                    with pytest.raises(QueryTimeoutError):
                        await dc._request_with_retry("GET", "/pdpc.json")
                await dc.get_database("pdpc")
                structlog.get_logger().info("tool_call", tool="list_tables", status="ok")
                assert http.pool_timeouts == times

        start = time.time()
        asyncio.run(main())
        end = time.time()
    finally:
        structlog.configure(**old)
    return buf.getvalue().splitlines(), start, end


def test_exactly_one_pool_timeout_is_counted_as_one_end_to_end(monkeypatch) -> None:
    """Invariant (R13): the zero-pool-timeout criterion is cleared only by
    positive evidence, and one timeout in the run window counts as one. The real
    upstream client hits ONE pool timeout; its real log line is counted inside
    the window as 1, and the verdict fails. (The old instruction, last minus
    first in-window `pool_timeouts_total`, gives 1 - 1 = 0 here.)"""
    lines, start, end = _server_log_with_timeouts(monkeypatch, 1)
    events = [json.loads(x) for x in lines if '"event": "upstream_pool_timeout"' in x]
    assert len(events) == 1, lines  # the documented grep pattern matches the real line
    assert events[0]["pool_timeouts_total"] == 1
    assert set(events[0]) >= {"event", "timestamp", "work_class", "pool_timeouts_total"}
    assert ch.pool_timeouts_from_log(lines, start=start, end=end) == 1
    figures = ch.ServerFigures(peak_rss_mb=180.0).with_pool_timeouts(1)
    status, reasons = ch.combine_verdict(ch.Findings(), figures)
    assert status == "FAIL" and any("1 upstream pool timeouts" in r for r in reasons)


def test_zero_events_with_telemetry_present_is_zero(monkeypatch) -> None:
    """Invariant (R13): a server log with records in the window and no pool
    timeout event is a positive zero."""
    lines, start, end = _server_log_with_timeouts(monkeypatch, 0)
    assert lines and not any("upstream_pool_timeout" in x for x in lines)
    assert ch.pool_timeouts_from_log(lines, start=start, end=end) == 0
    figures = ch.ServerFigures(peak_rss_mb=180.0).with_pool_timeouts(0)
    assert ch.combine_verdict(ch.Findings(), figures)[0] == "PASS"


def _rec(event: str, at: float, **kw) -> str:
    from datetime import UTC, datetime

    stamp = datetime.fromtimestamp(at, UTC).isoformat().replace("+00:00", "Z")
    return json.dumps({"event": event, "level": "info", "timestamp": stamp, **kw})


@pytest.mark.parametrize(
    ("label", "lines", "expected"),
    [
        ("no log lines at all", [], None),
        ("only non-JSON noise", ["uvicorn started", "", "Traceback ..."], None),
        ("records only long before the window", [_rec("tool_call", 1_000.0)], None),
        ("records only long after the window", [_rec("tool_call", 9_000_000.0)], None),
        (
            "records covering the window, no event",
            [_rec("tool_call", 4_000.0), _rec("tool_call", 5_000.0), _rec("tool_call", 6_000.0)],
            0,
        ),
        # A log that does not cover the window cannot show zero (R13): a log
        # rotated or cut mid-run has lost whatever the rest of the run logged.
        ("one record mid-window only, no event", [_rec("tool_call", 5_000.0)], None),
        ("log stops early in the run", [_rec("x", 4_000.0), _rec("x", 4_100.0)], None),
        ("log starts late in the run", [_rec("x", 5_900.0), _rec("x", 6_000.0)], None),
        ("only a record in the slack before the run", [_rec("x", 4_000.0 - 30)], None),
        ("covered within the skew slack", [_rec("x", 4_000.0 + 50), _rec("x", 6_000.0 - 50)], 0),
        (
            "an event in a log that does not cover the window still counts",
            [_rec("upstream_pool_timeout", 5_000.0, pool_timeouts_total=3)],
            1,
        ),
        (
            "one event before the window (not counted), none inside",
            [
                _rec("upstream_pool_timeout", 1_000.0, pool_timeouts_total=1),
                _rec("x", 4_000.0),
                _rec("x", 6_000.0),
            ],
            0,
        ),
        ("one event inside", [_rec("upstream_pool_timeout", 5_000.0, pool_timeouts_total=7)], 1),
        ("one event inside the skew slack", [_rec("upstream_pool_timeout", 4_000.0 - 30)], 1),
        ("an event with an unreadable time counts", ['{"event": "upstream_pool_timeout"}'], 1),
    ],
)
def test_the_window_count_and_unknown_telemetry(label, lines, expected) -> None:
    """Invariant (R13): events are counted inside the run window (+- the skew
    slack); zero needs a log that COVERS the window (a record within the slack
    of its start and of its end), otherwise it is unknown (None), never zero;
    any event found is counted even in a log that does not cover the window;
    an event whose time is unreadable is counted (fail safe)."""
    assert ch.pool_timeouts_from_log(lines, start=4_000.0, end=6_000.0) == expected, label


def _saved_run(tmp_path, start: float, end: float, *, window: bool = True) -> str:
    data = {"verdict": "NOT_ESTABLISHED", "run_findings": ch.Findings().to_dict()}
    if window:
        data["window_utc"] = {"start": start, "end": end}
    path = tmp_path / "run.json"
    path.write_text(json.dumps(data))
    return str(path)


@pytest.mark.parametrize(
    ("timeouts", "log", "expected_exit", "expected_status"),
    [
        (1, "real", 1, "FAIL"),
        (0, "real", 0, "PASS"),
        (0, "empty", 5, "NOT_ESTABLISHED"),
        (0, "missing", 2, None),
    ],
)
def test_the_cli_counts_the_server_log_in_the_recorded_window(
    monkeypatch, tmp_path, capsys, timeouts, log, expected_exit, expected_status
) -> None:
    """Invariant (R13), end to end through `--from-run --server-log`: one event
    fails, zero events with telemetry pass this criterion, an empty log stays
    unknown, an unreadable log is refused."""
    from scripts.perf import load_report

    lines, start, end = _server_log_with_timeouts(monkeypatch, timeouts)
    log_path = tmp_path / "server.log"
    if log == "real":
        log_path.write_text("\n".join(lines) + "\n")
    elif log == "empty":
        log_path.write_text("")
    (tmp_path / "server.json").write_text(json.dumps({"peak_rss_mb": 180}))
    argv = ["--from-run", _saved_run(tmp_path, start, end), "--server-log", str(log_path)]
    argv += ["--server-metrics", str(tmp_path / "server.json")]
    code = load_report.run_from_file(load_report.build_parser().parse_args(argv))
    out = capsys.readouterr()
    assert code == expected_exit, out
    if expected_status:
        assert f"## Verdict: {expected_status}" in out.out


@pytest.mark.parametrize("log", ["one event", "unreadable"])
def test_a_live_run_never_keeps_a_hand_typed_zero_against_the_log(
    monkeypatch, tmp_path, capsys, log
) -> None:
    """Invariant (R13): on a --target-url run, a log that contradicts a
    hand-typed `pool_timeouts: 0` (or cannot be read) leaves the count unknown;
    the run cannot PASS."""
    from scripts.perf import load_report

    server = TimedServer()
    monkeypatch.setattr(ch, "_post", server)
    report = run_virtual(
        lambda: ch.run_http(
            None, TARGET, _cold_plan(1), classes=[LT], clock=virtual_now, catalog_x=1
        )
    )

    async def fake_run_http(*args, **kwargs):
        return copy.copy(report)

    monkeypatch.setattr(ch, "run_http", fake_run_http)
    (tmp_path / "server.json").write_text(json.dumps({"pool_timeouts": 0, "peak_rss_mb": 100}))
    path = tmp_path / "server.log"
    if log == "one event":
        path.write_text(_rec("upstream_pool_timeout", report.window_start) + "\n")
    argv = ["--target-url", "https://staging.example.com", "--catalog-size", "1", "--cold-only"]
    argv += ["--concurrency", "1", "--server-metrics", str(tmp_path / "server.json")]
    argv += ["--server-log", str(path), "--json", str(tmp_path / "r.json")]
    code = load_report.run_target(load_report.build_parser().parse_args(argv))
    saved = json.loads((tmp_path / "r.json").read_text())
    assert saved["server_figures"]["pool_timeouts"] is None
    assert code != 0 and saved["verdict"] != "PASS"
    assert "the pool-timeout count is unknown" in capsys.readouterr().err


@pytest.mark.parametrize("latency", ["nan", "inf", "0", "-5"])
def test_a_non_finite_expected_latency_is_refused(latency) -> None:
    """Invariant (R14): the quota arithmetic's latency is a finite number > 0."""
    from scripts.perf import load_report

    with pytest.raises(SystemExit):
        load_report.build_parser().parse_args(["--expected-latency-ms", latency])
    with pytest.raises(ch.BadRate):
        ch.plan_quota(
            concurrency=1, duration_s=1, expected_latency_ms=float(latency), cold_requests=1,
            burst_requests=0, limits=BIG,
        )  # fmt: skip


def test_the_pool_timeout_count_is_given_once(tmp_path, capsys) -> None:
    """Invariant (R13): one source per figure: a count in --server-metrics AND a
    --server-log is refused, never silently preferred."""
    from scripts.perf import load_report

    (tmp_path / "server.json").write_text(json.dumps({"pool_timeouts": 0, "peak_rss_mb": 1}))
    (tmp_path / "server.log").write_text(_rec("tool_call", 5_000.0) + "\n")
    argv = ["--from-run", _saved_run(tmp_path, 4_000.0, 6_000.0)]
    argv += ["--server-metrics", str(tmp_path / "server.json")]
    argv += ["--server-log", str(tmp_path / "server.log")]
    assert load_report.run_from_file(load_report.build_parser().parse_args(argv)) == 2
    assert "given twice" in capsys.readouterr().err


def test_a_run_file_without_a_window_cannot_count_a_log(tmp_path, capsys) -> None:
    """Invariant (R13): without the recorded window the harness cannot count
    inside it: refused, not counted over the whole log."""
    from scripts.perf import load_report

    (tmp_path / "server.log").write_text(_rec("tool_call", 5_000.0) + "\n")
    argv = ["--from-run", _saved_run(tmp_path, 0, 0, window=False)]
    argv += ["--server-log", str(tmp_path / "server.log")]
    assert load_report.run_from_file(load_report.build_parser().parse_args(argv)) == 2
    assert "no recorded run window" in capsys.readouterr().err


def test_a_live_run_records_its_window_and_counts_the_log(monkeypatch, tmp_path, capsys):
    """Invariant (R13): a --target-url run records its UTC window in the run
    file, and --server-log is counted inside it."""
    from scripts.perf import load_report

    server = TimedServer()
    monkeypatch.setattr(ch, "_post", server)
    report = run_virtual(
        lambda: ch.run_http(
            None, TARGET, _cold_plan(1), classes=[LT], clock=virtual_now, catalog_x=1
        )
    )
    assert report.window_start is not None and report.window_end >= report.window_start

    async def fake_run_http(*args, **kwargs):
        return copy.copy(report)

    monkeypatch.setattr(ch, "run_http", fake_run_http)
    log = tmp_path / "server.log"
    log.write_text(_rec("upstream_pool_timeout", report.window_start, pool_timeouts_total=3) + "\n")
    argv = ["--target-url", "https://staging.example.com", "--catalog-size", "1", "--cold-only"]
    argv += ["--concurrency", "1", "--server-log", str(log), "--json", str(tmp_path / "r.json")]
    load_report.run_target(load_report.build_parser().parse_args(argv))
    saved = json.loads((tmp_path / "r.json").read_text())
    assert saved["server_figures"]["pool_timeouts"] == 1
    assert saved["window_utc"]["start"] == report.window_start
    assert saved["catalog_x"] == 1


def test_the_wrong_method_is_gone_from_the_instructions() -> None:
    """Invariant (R13): no instruction tells the operator to subtract the first
    in-window `pool_timeouts_total` from the last."""
    from pathlib import Path

    from scripts.perf import load_report

    root = Path(__file__).resolve().parents[1]
    texts = {
        "load_report help": load_report.__doc__ or "",
        "ServerFigures": ch.ServerFigures.__doc__ or "",
        "evidence": (root / "evidence/next/capacity-offline.md").read_text(),
    }
    for where, text in texts.items():
        flat = " ".join(text.split())
        assert "last minus the first `pool_timeouts_total`" not in flat, where
        assert "No event = 0" not in flat, where


# =====================================================================================
# Disclosed gaps: the burst note, a subset of the requested classes
# =====================================================================================


def test_a_skipped_burst_names_the_real_reason(monkeypatch) -> None:
    """Invariant: when the burst is skipped because the run had stopped, the
    note says so; "no search class had a valid reference" is said only when
    that is why."""
    search = _search("search_collection")
    answer = cap.Raw(
        False,
        {
            "data": [
                {"url": "https://example.test/a", "_citation": "c", "database": "d", "table": "t"}
            ],
            "pagination": {},
        },
    )

    async def post(client, target, cls, rid):
        return answer

    monkeypatch.setattr(ch, "_post", post)
    plan = ch.plan_quota(
        concurrency=1, duration_s=0.0, cold_requests=1, burst_requests=5, limits=BIG
    )
    report = run_virtual(
        lambda: ch.run_http(
            None, TARGET, plan, classes=[search], clock=virtual_now, catalog_x=1, max_requests=1
        )
    )
    note = next(r for r in report.run_findings().invalid if "burst requests were sent" in r)
    assert "run stopped (request budget reached)" in note and "valid reference" not in note, note

    bad = cap.Raw(True, None, BLANK)

    async def refuse(client, target, cls, rid):
        return bad

    monkeypatch.setattr(ch, "_post", refuse)
    report = run_virtual(
        lambda: ch.run_http(None, TARGET, plan, classes=[search], clock=virtual_now, catalog_x=1)
    )
    note = next(r for r in report.run_findings().invalid if "burst requests were sent" in r)
    assert "no search class had a valid reference" in note, note


def test_a_requested_class_that_did_not_run_fails_the_in_process_verdict() -> None:
    """Invariant: the in-process verdict covers every requested class at every
    size and latency; one that did not run is a failure, not a smaller PASS."""
    s = cap.PhaseStats(n=50, complete=50, lat_ms=[1.0] * 50)
    r = cap.RunResult(
        "list_tables", "list_tables", None, 1, 20.0, s, s, cap.PhaseStats(), True, [], False,
        1, 1, None, None, None, 0,
    )  # fmt: skip
    suite = cap.Suite("virtual", 50, [20.0], [1], results=[r])
    suite.requested_classes = ["list_tables"]
    assert rep.verdict(suite)[0], rep.verdict(suite)
    suite.requested_classes = ["list_tables", "query_table"]
    ok, why = rep.verdict(suite)
    assert not ok and any("did not run: query_table" in w for w in why), why


@pytest.mark.parametrize(
    "classes", ["list_tables,no_such_class", "no_such_class", ",", "list_tables,,nope"]
)
def test_a_classes_entry_matching_nothing_is_refused(classes, capsys) -> None:
    """Invariant: a requested class that cannot run is refused up front (exit
    2), never dropped from a run that could then pass without it."""
    from scripts.perf import load_report

    a = load_report.build_parser().parse_args(["--virtual", "--quiet", "--classes", classes])
    assert load_report.run_in_process(a) == 2
    assert "REFUSED" in capsys.readouterr().err


def test_an_unknown_ranking_is_refused(capsys) -> None:
    """`--rankings` takes the three modes (bm25 used to KeyError)."""
    from scripts.perf import load_report

    a = load_report.build_parser().parse_args(["--virtual", "--quiet", "--rankings", "fancy"])
    assert load_report.run_in_process(a) == 2


def test_a_class_subset_run_is_diagnostic_not_pass(capsys) -> None:
    """Invariant: a deliberate class subset never reads as a release verdict.
    In-process, a run covering less than the gate's classes, catalog sizes,
    rankings or latencies is DIAGNOSTIC (exit 4, the HTTP runner's code and
    wording), with a line saying what was covered."""
    from scripts.perf import load_report

    argv = ["--virtual", "--quiet", "--latencies-ms", "20", "--catalog-sizes", "1"]
    argv += ["--rankings", "legacy", "--classes", "describe_table", "--mixed-calls", "0"]
    code = load_report.run_in_process(load_report.build_parser().parse_args(argv))
    out = capsys.readouterr().out
    assert code == ch.EXIT_CODES["DIAGNOSTIC"] == 4, out
    assert "## Verdict: DIAGNOSTIC" in out and "## Verdict: PASS" not in out
    assert ch.VERDICT_MEANING["DIAGNOSTIC"] in out
    assert "a subset of the tool classes was requested (1 of " in out


# -- a synthetic, fully passing in-process suite, varied one dimension at a time ----------

_GOOD = cap.PhaseStats(n=50, complete=50, lat_ms=[1.0] * 50)


def _suite(
    *,
    classes: list[str] | None = None,
    sizes: tuple[int, ...] = rep.GATE_CATALOG_SIZES,
    latencies: tuple[float, ...] = rep.GATE_LATENCIES_MS,
    concurrency: int = cap.CONCURRENCY,
    mixed: bool = True,
    failing: str | None = None,
) -> cap.Suite:
    names = classes if classes is not None else rep.gate_class_names()
    suite = cap.Suite("virtual", concurrency, list(latencies), list(sizes))
    suite.requested_classes = list(names)
    for size in sizes:
        for lat in latencies:
            for n in names:
                bad = cap.PhaseStats(n=50, complete=0, incorrect=50, lat_ms=[1.0] * 50)
                warm = bad if n == failing else _GOOD
                suite.results.append(
                    cap.RunResult(
                        n,
                        "x",
                        None,
                        size,
                        lat,
                        _GOOD,
                        warm,
                        cap.PhaseStats(),
                        True,
                        [],
                        False,
                        1,
                        1,
                        None,
                        None,
                        None,
                        0,
                    )  # fmt: skip
                )
            if mixed:
                suite.mixed.append(
                    cap.RunResult(
                        f"{names[0]} (mixed)",
                        "x",
                        None,
                        size,
                        lat,
                        _GOOD,
                        _GOOD,
                        cap.PhaseStats(),
                        True,
                        [],
                        False,
                        1,
                        1,
                        None,
                        None,
                        None,
                        0,
                    )  # fmt: skip
                )
    return suite


def test_the_full_grid_still_passes() -> None:
    """Invariant: the full default grid's verdict is unchanged (PASS when every
    row passes, FAIL when one fails); coverage adds nothing to it."""
    assert rep.overall(_suite()) == ("PASS", [])
    status, why = rep.overall(_suite(failing="query_table"))
    assert status == "FAIL" and not any(w.startswith("diagnostic only") for w in why), why
    # A wider grid than the gate (more latencies) is still the full grid.
    assert rep.overall(_suite(latencies=(*rep.GATE_LATENCIES_MS, 150.0)))[0] == "PASS"


_LEGACY_ONLY = [n for n in rep.gate_class_names() if not n.endswith("@ranked")]


@pytest.mark.parametrize(
    ("label", "kwargs", "up_to", "says"),
    [
        ("by class", dict(classes=["describe_table"]), None, "subset of the tool classes"),
        ("by ranking", dict(classes=_LEGACY_ONLY), None, "rankings"),
        ("by catalog size", dict(sizes=(1,)), None, "catalog sizes"),
        ("by latency list", dict(latencies=(20.0,)), None, "latencies"),
        ("by the judged latencies", {}, 100.0, "latencies"),
        ("fewer workers", dict(concurrency=10), None, "workers"),
        ("no mixed workload", dict(mixed=False), None, "mixed workload"),
    ],
)
def test_a_run_covering_less_than_the_gate_is_diagnostic(label, kwargs, up_to, says) -> None:
    """Invariant: in-process, a run that covers less than the gate (classes,
    rankings, catalog sizes, latencies, workers, the mixed workload) is
    DIAGNOSTIC, never PASS, and says what it left out."""
    status, why = rep.overall(_suite(**kwargs), up_to_ms=up_to)
    assert status == "DIAGNOSTIC", (label, why)
    assert any(w.startswith("diagnostic only") and says in w for w in why), (label, why)


def test_a_subset_with_a_failing_class_stays_fail() -> None:
    """Invariant: a FAIL measured in a subset run stays FAIL (and still lists
    what the run did not cover)."""
    status, why = rep.overall(_suite(sizes=(1,), failing="describe_table"))
    assert status == "FAIL", why
    assert any(w.startswith("diagnostic only") for w in why), why
    md = rep.render_markdown(_suite(sizes=(1,), failing="describe_table"))
    assert "## Verdict: FAIL" in md


def test_the_cli_default_run_is_the_full_grid() -> None:
    """Invariant: a bare in-process run (the parser's defaults) covers the full
    grid, so its verdict can still be PASS; only a narrower run is DIAGNOSTIC."""
    from scripts.perf import load_report

    a = load_report.build_parser().parse_args([])
    suite = cap.Suite(
        "virtual",
        a.concurrency,
        [float(v) for v in a.latencies_ms.split(",")],
        [int(v) for v in a.catalog_sizes.split(",")],
    )
    rankings = tuple(a.rankings.split(","))
    suite.requested_classes = [c.name for c in cap.tool_classes(rankings=rankings)]
    suite.mixed.append(None)  # type: ignore[arg-type]  # a mixed workload ran (mixed_calls > 0)
    assert a.mixed_calls > 0 and a.classes is None
    assert rep.coverage_gaps(suite, up_to_ms=a.gate_up_to_ms) == []
    assert a.mixed_calls >= rep.GATE_MIXED_CALLS


@pytest.mark.parametrize("calls", [1, 10, 99])
def test_a_token_mixed_workload_is_diagnostic(calls) -> None:
    """Invariant: the mixed workload counts toward the gate only at its full
    size (the CLI default, 100 calls); a token mix (`--mixed-calls 1`) is a
    smaller run than the gate, DIAGNOSTIC, never PASS."""
    suite = _suite()
    suite.mixed_calls = calls
    status, why = rep.overall(suite)
    assert status == "DIAGNOSTIC", why
    assert any("mixed workload" in w for w in why), why
    suite.mixed_calls = rep.GATE_MIXED_CALLS
    assert rep.overall(suite) == ("PASS", [])


def test_run_suite_records_the_mixed_workload_size() -> None:
    """The suite remembers how many mixed calls it was asked for."""
    lt = [c for c in cap.tool_classes(rankings=()) if c.name == "list_databases"]
    suite = cap.run_suite_virtual(
        lt, latencies_ms=[0.0], catalog_sizes=[1], concurrency=2, mixed_calls=3
    )
    assert suite.mixed_calls == 3
