"""The staging capacity verdict cannot be a false PASS (review comments 7, 8, 17).

PERF-1 / PRD section 6 Capacity gate. These tests drive `tests/perf/capacity_http.py`
(the `--target-url` harness) with answers captured once from the real app, on the
virtual clock, so a full 30-minute, 50-worker soak of 300,000+ calls runs in
seconds; and the in-process harness against the real upstream client, so a server-side
upstream pool timeout is seen where the server sees it.

Comment 7: every way the run can stop, and every field the verdict reads, maps to a
verdict and an exit code; only a complete gate-shaped run with every criterion known
and passing is PASS (exit 0).
Comment 8: the steady-state mix is an unbounded, seeded, O(1)-memory stream.
Comment 17: the server counts upstream pool-acquisition timeouts before translating
them; in-process the harness reads that count, over HTTP the operator supplies it.
"""

from __future__ import annotations

import asyncio
import json
import tracemalloc
from collections.abc import Iterator, Sequence

import httpx
import pytest

from mcp_zeeker import config
from tests.perf import capacity as cap
from tests.perf import capacity_http as ch
from tests.perf.virtual_clock import run_virtual, virtual_now

pytestmark = pytest.mark.strict_fts_index

TARGET = ch.check_target("http://localhost:8000")
BIG = ch.Limits(1_000, 10_000_000, 10_000_000)
GOOD_SERVER = ch.ServerFigures(pool_timeouts=0, peak_rss_mb=180.0)
CALL_S = 0.25  # simulated server time per call: 50 workers x 1800 s / 0.25 s = 360,000 calls


# -- answers captured once from the real app ------------------------------------------


@pytest.fixture(scope="module")
def answers() -> dict[str, cap.Raw]:
    """One real answer per default staging class (fetch's URL derived from the
    query_table answer, as on staging), captured through the real ASGI app."""
    from tests.test_load_report import serve

    got: dict[str, cap.Raw] = {}
    real_post = ch._post

    async def recording(client, target, cls, rid):
        raw = await real_post(client, target, cls, rid)
        got[cls.name] = raw
        return raw

    async def main():
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ch, "_post", recording)
            async with serve(mp) as (client, _):
                plan = ch.plan_quota(
                    concurrency=1, duration_s=0, cold_requests=10, burst_requests=0, limits=BIG
                )
                return await ch.run_http(client, TARGET, plan)

    report = asyncio.run(main())
    expected = {
        "list_databases",
        "list_tables",
        "describe_table",
        "query_table",
        "fetch",
        "search_default@legacy",
        "search_collection@legacy",
        "search_widest@legacy",
        "search_all_databases@legacy",
    }
    assert set(got) == expected, sorted(got)
    assert all(report.references[n] is not None for n in expected), report.reference_problems
    return got


class FakeServer:
    """A stand-in for `_post`: every call takes CALL_S of (virtual) server time and
    returns the captured answer. Records the class of every call it receives."""

    def __init__(self, answers: dict[str, cap.Raw], *, record: bool = False) -> None:
        self.answers = answers
        self.calls = 0
        self.seen: list[str] | None = [] if record else None
        self.override: dict[int, cap.Raw | Exception] = {}  # call number -> answer

    async def __call__(self, client, target, cls, rid):
        self.calls += 1
        if self.seen is not None:
            self.seen.append(cls.name)
        await asyncio.sleep(CALL_S)
        forced = self.override.get(self.calls)
        if isinstance(forced, Exception):
            raise forced
        return forced or self.answers[cls.name]


def gate_plan(**overrides) -> ch.QuotaPlan:
    kwargs = dict(
        concurrency=50,
        duration_s=ch.GATE_DURATION_S,
        cold_requests=10,
        burst_requests=20,
        limits=BIG,
    )
    kwargs.update(overrides)
    return ch.plan_quota(**kwargs)


def run(
    server: FakeServer,
    plan: ch.QuotaPlan,
    *,
    monkeypatch,
    classes: Sequence[cap.ToolClass] | None = None,
    **kwargs,
) -> ch.HttpReport:
    monkeypatch.setattr(ch, "_post", server)
    kwargs.setdefault("fresh_server", True)
    kwargs.setdefault("catalog_x", 1)
    return run_virtual(
        lambda: ch.run_http(None, TARGET, plan, classes=classes, clock=virtual_now, **kwargs)
    )


@pytest.fixture(scope="module")
def full_run(answers) -> tuple[ch.HttpReport, FakeServer]:
    """The complete gate run: cold samples, 50 workers x 1800 s, a burst of 20."""
    server = FakeServer(answers)
    with pytest.MonkeyPatch.context() as mp:
        report = run(server, gate_plan(), monkeypatch=mp)
    return report, server


def with_server(report: ch.HttpReport, figures: ch.ServerFigures) -> ch.HttpReport:
    import copy

    out = copy.copy(report)
    out.server = figures
    return out


# -- comment 8: the request mix lasts the whole soak ---------------------------------------


def test_a_full_soak_runs_past_100000_calls_through_burst_and_report(full_run) -> None:
    report, server = full_run
    steady = sum(s.n for s in report.steady.values())
    assert steady > 300_000, steady  # the old finite list ran out at 100,000
    assert report.stopped_for is None and report.harness_error is None
    assert report.steady_ran and report.steady_elapsed_s >= ch.GATE_DURATION_S
    assert report.burst_sent == 20
    assert report.requests_sent == server.calls == 9 + steady + 20
    assert all(s.complete == s.n for s in report.steady.values())
    md = ch.render_http_markdown(with_server(report, GOOD_SERVER))
    assert "## Verdict: PASS" in md


def test_the_soak_keeps_the_documented_mix(full_run) -> None:
    report, _ = full_run
    steady = {name.split("@")[0]: s.n for name, s in report.steady.items()}
    assert set(steady) == set(cap.MIXED_WEIGHTS)
    total = sum(steady.values())
    for base, weight in cap.MIXED_WEIGHTS.items():
        assert steady[base] / total == pytest.approx(weight, abs=0.01), base


def test_the_mix_is_an_unbounded_seeded_stream_that_extends_the_old_sequence() -> None:
    classes = cap.tool_classes(rankings=("legacy",))
    stream = cap.mixed_stream(classes, seed=0)
    assert isinstance(stream, Iterator) and not isinstance(stream, Sequence)
    first = [next(stream) for _ in range(5_000)]
    assert first == cap.mixed_sequence(classes, 5_000), "same draws as the bounded sequence"
    again = cap.mixed_stream(classes, seed=0)
    assert [next(again) for _ in range(5_000)] == first, "same seed, same sequence"
    other = cap.mixed_stream(classes, seed=1)
    assert [next(other) for _ in range(200)] != first[:200]
    for _ in range(300_000):  # well past the old 100,000 limit
        next(stream)


def test_the_stream_holds_constant_memory() -> None:
    classes = cap.tool_classes(rankings=("legacy",))
    stream = cap.mixed_stream(classes, seed=0)
    next(stream)
    tracemalloc.start()
    try:
        for _ in range(500_000):
            next(stream)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 64 * 1024, f"the stream materialised its sequence ({peak} bytes peak)"


def test_two_runs_with_the_same_seed_issue_the_same_requests(answers, monkeypatch) -> None:
    plan = gate_plan(duration_s=60.0)
    first, second = FakeServer(answers, record=True), FakeServer(answers, record=True)
    run(first, plan, monkeypatch=monkeypatch, seed=7)
    run(second, plan, monkeypatch=monkeypatch, seed=7)
    assert first.seen and first.seen == second.seen
    assert len(first.seen) > 10_000
    third = FakeServer(answers, record=True)
    run(third, plan, monkeypatch=monkeypatch, seed=8)
    assert third.seen != first.seen


# -- comment 7: stop reason -> verdict -> exit code ------------------------------------------


def verdict_of(report: ch.HttpReport, figures: ch.ServerFigures = GOOD_SERVER) -> str:
    return with_server(report, figures).verdict()[0]


def test_the_complete_gate_run_passes_only_with_the_server_figures(full_run) -> None:
    report, _ = full_run
    assert verdict_of(report) == "PASS"
    status, reasons = verdict_of(report, ch.ServerFigures()), None
    assert status == "NOT_ESTABLISHED"
    status, reasons = with_server(report, ch.ServerFigures()).verdict()
    assert any("pool timeouts not supplied" in r for r in reasons)
    assert any("RSS not supplied" in r for r in reasons)
    assert verdict_of(report, ch.ServerFigures(pool_timeouts=0)) == "NOT_ESTABLISHED"
    assert verdict_of(report, ch.ServerFigures(peak_rss_mb=100.0)) == "NOT_ESTABLISHED"


def test_zero_requests_is_invalid(answers, monkeypatch) -> None:
    report = run(FakeServer(answers), gate_plan(), monkeypatch=monkeypatch, max_requests=0)
    status, reasons = with_server(report, GOOD_SERVER).verdict()
    assert report.requests_sent == 0 and status == "INVALID"
    assert any("no request was sent" in r for r in reasons)


def test_one_request_then_the_budget_is_invalid(answers, monkeypatch) -> None:
    report = run(FakeServer(answers), gate_plan(), monkeypatch=monkeypatch, max_requests=1)
    status, reasons = with_server(report, GOOD_SERVER).verdict()
    assert report.requests_sent == 1 and status == "INVALID"
    assert any("request budget reached" in r for r in reasons)
    assert any("no cold sample for" in r and "list_tables" in r for r in reasons)
    assert any("steady-state phase did not run" in r for r in reasons)


@pytest.mark.parametrize("where", ["steady", "burst"])
def test_the_declared_daily_limit_running_out_mid_phase_is_invalid(
    answers, monkeypatch, where
) -> None:
    calls_in_full_run = 9 + 50 * int(ch.GATE_DURATION_S / CALL_S) + 20
    per_day = 9 + 1_000 if where == "steady" else calls_in_full_run - 5
    plan = gate_plan(limits=ch.Limits(1_000, 10_000_000, per_day))
    report = run(FakeServer(answers), plan, monkeypatch=monkeypatch)
    status, reasons = with_server(report, GOOD_SERVER).verdict()
    assert report.stopped_for == "request budget reached" and report.requests_sent == per_day
    assert status == "INVALID", reasons
    if where == "steady":
        assert any("the steady state ran" in r for r in reasons)
        assert report.burst_sent == 0
    else:
        assert report.steady_elapsed_s >= ch.GATE_DURATION_S
        assert any("burst requests were sent" in r for r in reasons)


def test_a_server_429_is_invalid(answers, monkeypatch) -> None:
    server = FakeServer(answers)
    server.override[500] = ch.parse_response(429, "application/json", "{}")
    report = run(server, gate_plan(), monkeypatch=monkeypatch)
    status, reasons = with_server(report, GOOD_SERVER).verdict()
    assert report.throttled and status == "INVALID"
    assert any("throttled" in r for r in reasons)


def test_all_requests_failing_is_invalid(answers, monkeypatch) -> None:
    down = {n: cap.Raw(True, None, "ConnectError", transport_error="ConnectError") for n in answers}
    report = run(FakeServer(down), gate_plan(), monkeypatch=monkeypatch)
    status, reasons = with_server(report, GOOD_SERVER).verdict()
    assert status == "INVALID"
    assert any("steady-state phase did not run" in r for r in reasons)
    assert any(r.startswith("fails: list_tables/cold") for r in reasons)
    assert ch.EXIT_CODES[status] != 0


def test_a_requested_class_with_no_sample_is_invalid(answers, monkeypatch) -> None:
    """fetch is derived from the query_table answer; an answer with no URL leaves
    the fetch class unmeasured, which must not be silently dropped."""
    no_url = dict(answers)
    data = json.loads(json.dumps(answers["query_table"].data))
    url_column = config.CATALOG.table(cap.FIXTURE_DB, cap.FIXTURE_TABLE).url_column
    for row in data["data"]:
        row.pop(url_column, None)
    no_url["query_table"] = cap.Raw(False, data, answers["query_table"].text)
    report = run(FakeServer(no_url), gate_plan(duration_s=10.0), monkeypatch=monkeypatch)
    status, reasons = with_server(report, GOOD_SERVER).verdict()
    assert "fetch" in report.requested_classes and "fetch" not in report.cold
    assert status == "INVALID" and any("no cold sample for fetch" in r for r in reasons)


def test_a_steady_class_with_zero_samples_is_invalid(full_run) -> None:
    import copy

    report = copy.copy(full_run[0])
    report.steady = {k: v for k, v in report.steady.items() if k != "describe_table"}
    status, reasons = with_server(report, GOOD_SERVER).verdict()
    assert status == "INVALID"
    assert any("no steady-state sample for describe_table" in r for r in reasons)


def test_a_short_diagnostic_run_missing_a_mix_class_stays_diagnostic(full_run) -> None:
    import copy

    report = copy.copy(full_run[0])
    report.plan = gate_plan(duration_s=10.0)
    report.steady_elapsed_s = 10.0
    report.steady = {k: v for k, v in report.steady.items() if k != "describe_table"}
    findings = with_server(report, GOOD_SERVER).findings()
    assert not findings.invalid
    assert "no steady-state sample for describe_table" in findings.diagnostic
    assert findings.status == "DIAGNOSTIC"


def test_a_steady_state_shorter_than_requested_is_invalid(full_run) -> None:
    import copy

    report = copy.copy(full_run[0])
    report.steady_elapsed_s = ch.GATE_DURATION_S - 1
    status, reasons = with_server(report, GOOD_SERVER).verdict()
    assert status == "INVALID" and any("the steady state ran" in r for r in reasons)


def test_a_harness_error_is_invalid_and_still_reported(answers, monkeypatch) -> None:
    server = FakeServer(answers)
    server.override[2_000] = ValueError("unexpected answer shape")
    report = run(server, gate_plan(), monkeypatch=monkeypatch)
    status, reasons = with_server(report, GOOD_SERVER).verdict()
    assert report.harness_error == "ValueError" and status == "INVALID"
    assert any("harness failed mid-run (ValueError)" in r for r in reasons)
    assert "unexpected answer shape" not in " ".join(reasons)
    assert "## Verdict: INVALID" in ch.render_http_markdown(report)


def test_wrong_answers_in_the_steady_state_fail(answers, monkeypatch) -> None:
    server = FakeServer(answers)
    wrong = cap.Raw(False, {"data": []}, "")
    for n in range(100, 100 + 2_000):  # 2,000 empty answers in a 360,000-call run
        server.override[n] = wrong
    report = run(server, gate_plan(), monkeypatch=monkeypatch)
    status, reasons = with_server(report, GOOD_SERVER).verdict()
    assert report.stopped_for is None and status == "FAIL", reasons
    assert any("complete-correct" in r and "/steady" in r for r in reasons)


def test_a_rejected_reference_answer_fails(answers, monkeypatch) -> None:
    bad = dict(answers)
    bad["describe_table"] = cap.Raw(False, {}, "")
    report = run(FakeServer(bad), gate_plan(duration_s=10.0), monkeypatch=monkeypatch)
    assert report.references["describe_table"] is None
    assert "describe_table" not in report.steady_required
    findings = with_server(report, GOOD_SERVER).findings()
    assert any(r.startswith("describe_table/cold") for r in findings.failed)


@pytest.mark.parametrize(
    ("label", "plan_overrides", "run_kwargs", "why"),
    [
        ("cold only", {"duration_s": 0.0, "burst_requests": 0}, {}, "steady state of 0 s"),
        ("short", {"duration_s": 60.0}, {}, "steady state of 60 s"),
        ("few workers", {"concurrency": 10}, {}, "10 workers"),
        ("no burst", {"burst_requests": 0}, {}, "no search-heavy burst"),
        ("paced", {"rate_per_minute": 600.0}, {}, "paced"),
        ("capped", {}, {"max_requests": 10_000_000}, "--max-requests"),
    ],
)
def test_a_run_asked_for_less_than_the_gate_is_diagnostic(
    answers, monkeypatch, label, plan_overrides, run_kwargs, why
) -> None:
    if label in ("few workers", "no burst", "capped", "paced"):
        plan_overrides.setdefault("duration_s", ch.GATE_DURATION_S)
    report = run(
        FakeServer(answers), gate_plan(**plan_overrides), monkeypatch=monkeypatch, **run_kwargs
    )
    status, reasons = with_server(report, GOOD_SERVER).verdict()
    assert report.stopped_for is None, report.stopped_for
    assert status == "DIAGNOSTIC", reasons
    assert any(why in r for r in reasons), reasons
    assert ch.EXIT_CODES[status] not in (0, 1)
    assert "DIAGNOSTIC ONLY, NOT THE GATE" in ch.render_http_markdown(report)


def test_a_class_subset_is_diagnostic(answers, monkeypatch) -> None:
    classes = [c for c in cap.tool_classes(rankings=("legacy",)) if c.name == "list_tables"]
    report = run(
        FakeServer(answers), gate_plan(duration_s=10.0), monkeypatch=monkeypatch, classes=classes
    )
    findings = with_server(report, GOOD_SERVER).findings()
    assert any("subset of the tool classes" in r for r in findings.diagnostic)


def test_an_undeclared_cold_start_is_not_established(full_run) -> None:
    import copy

    report = copy.copy(full_run[0])
    report.fresh_server_declared = False
    status, reasons = with_server(report, GOOD_SERVER).verdict()
    assert status == "NOT_ESTABLISHED" and any("--fresh-server" in r for r in reasons)


def test_every_verdict_has_an_exit_code_and_only_pass_exits_zero() -> None:
    assert set(ch.EXIT_CODES) == set(ch.VERDICTS)
    assert [v for v, code in ch.EXIT_CODES.items() if code == 0] == ["PASS"]
    assert len(set(ch.EXIT_CODES.values()) | {ch.EXIT_REFUSED}) == len(ch.VERDICTS) + 1
    assert set(ch.VERDICT_MEANING) == set(ch.VERDICTS)


@pytest.mark.parametrize(
    ("figures", "expected_status", "expected_exit"),
    [
        ({"pool_timeouts": 0, "peak_rss_mb": 180}, "PASS", 0),
        ({"pool_timeouts": 1, "peak_rss_mb": 180}, "FAIL", 1),
        ({"pool_timeouts": 0, "peak_rss_mb": 300}, "FAIL", 1),
        (None, "NOT_ESTABLISHED", 5),
    ],
)
def test_the_cli_exit_code_follows_the_verdict(
    full_run, tmp_path, monkeypatch, capsys, figures, expected_status, expected_exit
) -> None:
    from scripts.perf import load_report

    report, _ = full_run

    async def fake_run_http(*args, **kwargs):
        import copy

        return copy.copy(report)

    monkeypatch.setattr(ch, "run_http", fake_run_http)
    argv = [
        "--target-url",
        "https://staging.example.com",
        "--catalog-size",
        "1",
        "--fresh-server",
        "--limit-burst",
        "1000",
        "--limit-per-minute",
        "10000000",
        "--limit-per-day",
        "10000000",
        "--json",
        str(tmp_path / "run.json"),
    ]
    if figures is not None:
        (tmp_path / "server.json").write_text(json.dumps(figures))
        argv += ["--server-metrics", str(tmp_path / "server.json")]
    code = load_report.run_target(load_report.build_parser().parse_args(argv))
    saved = json.loads((tmp_path / "run.json").read_text())
    assert (code, saved["verdict"]) == (expected_exit, expected_status)
    assert f"## Verdict: {expected_status}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("label", "overrides", "expected"),
    [
        ("zero requests", {"requests_sent": 0, "stopped_for": "request budget reached"}, 3),
        ("throttled", {"throttled": True, "stopped_for": "HTTP 429 from the server"}, 3),
        ("harness error", {"harness_error": "ValueError", "stopped_for": "harness error"}, 3),
        ("short steady", {"steady_elapsed_s": 5.0}, 3),
        ("no burst sent", {"burst_sent": 0}, 3),
        ("cold-only plan", {"plan": "cold-only"}, 4),
    ],
)
def test_the_cli_exits_non_zero_for_incomplete_runs(
    full_run, monkeypatch, capsys, tmp_path, label, overrides, expected
) -> None:
    import copy

    from scripts.perf import load_report

    report = copy.copy(full_run[0])
    for k, v in overrides.items():
        if k == "plan":
            report.plan = gate_plan(duration_s=0.0, burst_requests=0)
        else:
            setattr(report, k, v)

    async def fake_run_http(*args, **kwargs):
        return report

    (tmp_path / "server.json").write_text(json.dumps({"pool_timeouts": 0, "peak_rss_mb": 100}))
    monkeypatch.setattr(ch, "run_http", fake_run_http)
    argv = [
        "--target-url",
        "https://staging.example.com",
        "--catalog-size",
        "1",
        "--fresh-server",
        "--limit-burst",
        "1000",
        "--limit-per-minute",
        "10000000",
        "--limit-per-day",
        "10000000",
        "--server-metrics",
        str(tmp_path / "server.json"),
    ]
    assert load_report.run_target(load_report.build_parser().parse_args(argv)) == expected


# -- comment 17: operator-supplied server figures -----------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        [],
        "0",
        {"pool_timeouts": True, "peak_rss_mb": 100},
        {"pool_timeouts": -1},
        {"pool_timeouts": 0.5},
        {"pool_timeouts": "0"},
        {"peak_rss_mb": 0},
        {"peak_rss_mb": float("nan")},
        {"peak_rss_mb": False},
        {"pool_timeouts": 0, "rss": 100},
    ],
)
def test_server_figures_are_parsed_strictly(data) -> None:
    with pytest.raises(ch.BadServerFigures):
        ch.ServerFigures.parse(data)


def test_server_figures_parse_and_partial_figures_stay_unknown() -> None:
    assert ch.ServerFigures.parse({"pool_timeouts": 0, "peak_rss_mb": 200}) == ch.ServerFigures(
        0, 200.0
    )
    assert ch.ServerFigures.parse({}) == ch.ServerFigures()
    assert ch.server_findings(ch.ServerFigures(0, None)).unknown
    assert ch.server_findings(ch.ServerFigures(None, 10.0)).unknown


def test_one_server_pool_timeout_fails_an_otherwise_perfect_http_run(full_run) -> None:
    report, _ = full_run
    status, reasons = with_server(report, ch.ServerFigures(1, 180.0)).verdict()
    assert status == "FAIL"
    assert reasons == ["fails: server logged 1 upstream pool timeouts (gate: zero)"]


def test_server_figures_can_be_added_to_a_saved_run(full_run, tmp_path, capsys) -> None:
    from scripts.perf import load_report

    report, _ = full_run
    (tmp_path / "run.json").write_text(
        json.dumps({"run_findings": report.run_findings().to_dict(), "verdict": "x"})
    )
    (tmp_path / "good.json").write_text(json.dumps({"pool_timeouts": 0, "peak_rss_mb": 120.5}))
    (tmp_path / "bad.json").write_text(json.dumps({"pool_timeouts": 2, "peak_rss_mb": 120.5}))
    (tmp_path / "broken.json").write_text("{")
    parse = load_report.build_parser().parse_args

    def go(*extra: str) -> int:
        return load_report.run_from_file(parse(["--from-run", str(tmp_path / "run.json"), *extra]))

    assert go("--server-metrics", str(tmp_path / "good.json")) == 0
    assert go("--server-metrics", str(tmp_path / "bad.json")) == 1
    assert go() == 5
    assert go("--server-metrics", str(tmp_path / "broken.json")) == ch.EXIT_REFUSED
    (tmp_path / "run.json").write_text(json.dumps({"verdict": "PASS"}))
    assert go("--server-metrics", str(tmp_path / "good.json")) == ch.EXIT_REFUSED
    capsys.readouterr()


def test_server_metrics_are_refused_for_an_in_process_run(monkeypatch) -> None:
    from scripts.perf import load_report

    monkeypatch.setattr("sys.argv", ["load_report.py", "--virtual", "--server-metrics", "x"])
    with pytest.raises(SystemExit) as exc:
        load_report.main()
    assert exc.value.code == 2


# -- comment 17: the server counts its own upstream pool timeouts ----------------------------


CANARY = "ZK_POOL_CANARY_51e"


class PoolTimeoutOn(httpx.AsyncBaseTransport):
    """Raises httpx.PoolTimeout (what httpx's pool raises when no connection
    frees up in time) for requests whose path matches; passes the rest on."""

    def __init__(self, inner: httpx.AsyncBaseTransport, *, path_part: str, times: int) -> None:
        self.inner, self.path_part, self.left = inner, path_part, times

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.left and self.path_part in request.url.path:
            self.left -= 1
            raise httpx.PoolTimeout(f"no connection for {request.url}")
        return await self.inner.handle_async_request(request)


def test_the_pool_timeout_event_fields_are_locked() -> None:
    assert config.UPSTREAM_POOL_TIMEOUT_FIELDS == (
        "request_id",
        "ip_prefix",
        "work_class",
        "pool_timeouts_total",
    )


async def test_the_upstream_client_counts_a_pool_timeout_before_translation() -> None:
    from structlog.testing import capture_logs

    from mcp_zeeker.core.datasette_client import DatasetteClient, QueryTimeoutError
    from mcp_zeeker.core.http_client import build_http_client

    inner = httpx.MockTransport(lambda r: httpx.Response(200, json={"tables": []}))
    inject = PoolTimeoutOn(inner, path_part="pdpc", times=1)
    with capture_logs() as logs:
        async with build_http_client(transport=inject) as http:
            assert http.pool_timeouts == 0
            dc = DatasetteClient(http)
            with pytest.raises(QueryTimeoutError):  # the caller still sees a query timeout
                await dc._request_with_retry("GET", f"/pdpc.json?_search={CANARY}")
            assert http.pool_timeouts == 1
            await dc.get_database("pdpc")  # no timeout now: the count does not move
            assert http.pool_timeouts == 1
            inject.left = 1
            with pytest.raises(httpx.PoolTimeout):  # the direct path (MetadataCache) too
                await http.get(f"/pdpc/-/metadata.json?q={CANARY}")
            assert http.pool_timeouts == 2
    events = [e for e in logs if e["event"] == "upstream_pool_timeout"]
    assert [e["pool_timeouts_total"] for e in events] == [1, 2]
    for e in events:
        # request_id / ip_prefix arrive from contextvars in production.
        assert set(e) - {"event", "log_level"} == set(config.UPSTREAM_POOL_TIMEOUT_FIELDS) - {
            "request_id",
            "ip_prefix",
        }
        assert e["work_class"] in ("direct", "search", "background")
    assert CANARY not in json.dumps(logs) and "pdpc" not in json.dumps(events)


def test_a_pool_timeout_reaches_the_caller_as_the_same_query_timeout() -> None:
    """The caller-visible error is exactly what it was: no new code or literal.
    (query_table reports any failed row read, a timeout included, as
    `upstream_unavailable`; DatasetteClient alone maps it to QueryTimeoutError.)"""
    qt = next(c for c in cap.tool_classes(rankings=()) if c.name == "query_table")

    async def main():
        async with cap.sized_env(1) as env:
            await env.client.call_tool(qt.tool, qt.args, raise_on_error=False)  # warm
            env.http._transport = PoolTimeoutOn(
                env.http._transport, path_part=cap.FIXTURE_TABLE, times=1
            )
            res = await env.client.call_tool(qt.tool, qt.args, raise_on_error=False)
            return cap.raw_from_result(res), env.http.pool_timeouts

    raw, count = run_virtual(main)
    # Exactly the text the same call gave before the server counted pool timeouts
    # (checked against the unchanged client): a fixed literal, no URL, no new code.
    assert raw.is_error and raw.text == "upstream_unavailable: upstream call failed", raw.text
    assert count == 1


def test_in_process_one_server_pool_timeout_fails_the_row_at_99_9_percent() -> None:
    """1,000 warm query_table calls (one upstream row request each, no shared
    single-flight), one of them hits an upstream pool timeout: the class is
    99.9% complete-correct, above the 99.5% threshold, and still FAILS on the
    pool-timeout criterion alone."""
    qt = next(c for c in cap.tool_classes(rankings=()) if c.name == "query_table")

    async def main():
        async with cap.sized_env(1) as env:
            res = await env.client.call_tool(qt.tool, qt.args, raise_on_error=False)
            ref, problems = cap.make_reference(qt, cap.raw_from_result(res))
            assert ref is not None, problems
            env.upstream.latency_s = 0.02
            inject = PoolTimeoutOn(env.http._transport, path_part=cap.FIXTURE_TABLE, times=0)
            env.http._transport = inject
            stats = {qt.name: cap.PhaseStats()}
            await cap.fire(
                env, [qt] * 500, {qt.name: ref}, concurrency=50, clock=virtual_now, stats=stats
            )
            inject.left = 1
            await cap.fire(
                env, [qt] * 500, {qt.name: ref}, concurrency=50, clock=virtual_now, stats=stats
            )
            return stats[qt.name], len(env.upstream.seen)

    s, _ = run_virtual(main)
    assert s.n == 1_000 and s.complete == 999 and s.complete_rate == pytest.approx(0.999)
    assert s.errored == {"upstream_unavailable": 1}
    assert s.pool_timeouts == 0, "the harness's own client saw nothing"
    assert s.server_pool_timeouts == 1, "the server's count was read directly"
    row = cap.gate_row(qt.name, 1, 20.0, "warm", s, reference_ok=True)
    assert not row.passed
    assert row.reasons == ("1 upstream pool timeouts (server side)",)


# -- the safety properties still hold --------------------------------------------------------


def test_a_whole_run_sends_no_bypass_or_forwarded_header_and_only_tool_calls(answers) -> None:
    """Every request of a run (cold, steady, burst), recorded at the transport."""
    by_call = {}
    for name, raw in answers.items():
        by_call[name] = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "content": [{"type": "text", "text": raw.text}],
                    "structuredContent": raw.data,
                    "isError": raw.is_error,
                },
            }
        )
    classes = {c.name: c for c in cap.tool_classes(rankings=("legacy",), fetch_url=None)}
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        await asyncio.sleep(CALL_S)
        params = json.loads(request.content)["params"]
        name = next(
            (
                n
                for n, c in classes.items()
                if c.tool == params["name"] and c.args == params["arguments"]
            ),
            "fetch",
        )
        return httpx.Response(200, text=by_call[name], headers={"content-type": "application/json"})

    async def main():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            plan = gate_plan(duration_s=30.0, concurrency=10, burst_requests=10)
            return await ch.run_http(client, TARGET, plan, clock=virtual_now, fresh_server=True)

    report = run_virtual(main)
    assert report.requests_sent == len(seen) > 1_000
    assert report.burst_sent == 10 and report.steady_ran
    for request in seen:
        headers = {k.lower() for k in request.headers}
        assert "x-soak-bypass" not in headers and "x-forwarded-for" not in headers
        assert "authorization" not in headers and "cookie" not in headers
        assert request.method == "POST" and request.url.path == "/mcp/"
        assert request.url.host == "localhost"
        assert json.loads(request.content)["method"] == "tools/call"


def test_the_staging_guard_and_no_override_still_hold() -> None:
    from scripts.perf import load_report

    for url in ("https://mcp.zeeker.sg", "https://data.zeeker.sg", "https://example.com"):
        with pytest.raises(ch.TargetRefused):
            ch.check_target(url)
    flags = {a for act in load_report.build_parser()._actions for a in act.option_strings}
    assert not {f for f in flags if any(w in f for w in ("prod", "force", "bypass", "admin"))}
    assert "--rss-from-admin-metrics" not in flags, "nothing reads the soak bypass token"
    import inspect

    assert "SOAK_BYPASS_TOKEN" not in inspect.getsource(load_report)
    assert "rss_kb_from_remote" not in inspect.getsource(load_report)
    assert {k.lower() for k in ch.request_headers()} == {"content-type", "accept", "user-agent"}


def test_an_in_process_suite_with_nothing_evaluated_is_not_a_pass() -> None:
    """`--classes` matching nothing, or `--gate-up-to-ms` below every latency,
    used to leave zero rows and an empty (passing) verdict."""
    from tests.perf import capacity_report as rep

    ok, why = rep.verdict(cap.Suite("virtual", 50, [20.0], [1]))
    assert not ok and any("nothing was measured" in w for w in why)


def test_an_unreadable_server_figures_file_on_a_live_run_is_not_a_pass(
    full_run, monkeypatch, tmp_path, capsys
) -> None:
    import copy

    from scripts.perf import load_report

    report = copy.copy(full_run[0])

    async def fake_run_http(*args, **kwargs):
        return report

    monkeypatch.setattr(ch, "run_http", fake_run_http)
    (tmp_path / "server.json").write_text('{"pool_timeouts": true}')
    argv = [
        "--target-url",
        "https://staging.example.com",
        "--catalog-size",
        "1",
        "--fresh-server",
        "--limit-burst",
        "1000",
        "--limit-per-minute",
        "10000000",
        "--limit-per-day",
        "10000000",
        "--server-metrics",
        str(tmp_path / "server.json"),
    ]
    assert load_report.run_target(load_report.build_parser().parse_args(argv)) == 5
    captured = capsys.readouterr()
    assert "REFUSED" in captured.err and "## Verdict: NOT_ESTABLISHED" in captured.out


def test_a_dry_run_sends_nothing_and_prints_no_verdict(monkeypatch, capsys) -> None:
    from scripts.perf import load_report

    async def must_not_run(*args, **kwargs):
        raise AssertionError("a dry run sent requests")

    monkeypatch.setattr(ch, "run_http", must_not_run)
    argv = ["--target-url", "https://staging.example.com", "--dry-run", "--cold-only"]
    argv += ["--concurrency", "1"]
    assert load_report.run_target(load_report.build_parser().parse_args(argv)) == 0
    captured = capsys.readouterr()
    assert "Verdict" not in captured.out + captured.err
    assert "fits the declared limits" in captured.err
