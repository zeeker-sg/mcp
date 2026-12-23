"""Capacity report for the real tools (PRD section 6 "Capacity" gate, PERF-1).

Two modes, one workload, one verification, one gate:

  In-process (default; nothing leaves the machine, no port is bound):
    uv run python scripts/perf/load_report.py --latencies-ms 20,50,100,200 \\
        --json capacity.json > capacity.md
    uv run python scripts/perf/load_report.py --virtual     # deterministic

  Against a STAGING server over the deployed transport (you run this; CI never does):
    uv run python scripts/perf/load_report.py --target-url https://staging.example \\
        --catalog-size 1 --duration 1800 --concurrency 50 --burst 20 --fresh-server \\
        --expected-latency-ms 10 --limit-burst 200 --limit-per-minute 300000 \\
        --limit-per-day 10000000 --json out.json
    add --dry-run first: it prints the quota arithmetic and exits.

In-process: every non-fragment tool class (list_databases, list_tables,
describe_table, query_table, fetch, search by default scope / one collection /
the widest collection scope / every database, in legacy and ranked mode) at
concurrency 50 against a mock upstream with a configurable per-request latency,
cold and warm separately, on the reviewed catalog and on a catalog grown to 10x
with unrelated synthetic collections, plus a mixed workload and a cancellation
probe. Each answer is VERIFIED against the expected rows (row identity and
count, a citation on every row, no coverage gap); a fast wrong or empty answer
counts as `incorrect`, never as success.

--target-url refuses production and any host that is not recognisably staging
or loopback. There is no override. It sends no X-Forwarded-For and no
X-Soak-Bypass (to any path), never retries, and stops on the first HTTP 429 (the
run is then INVALID: it measured the limiter). It prints the quota arithmetic
first and refuses a plan the declared limits cannot carry. Isolate capacity from
the anonymous per-IP quotas with a staging instance that gives this runner its
own allowance (PRD: "independent test identities or a private load harness"),
and declare that instance's limits with --limit-* (give --limit-per-day
headroom: a closed loop can send more than the estimate, and reaching the
declared limit stops the run, which makes it INVALID).

What only the server knows is an operator input, never guessed:
  --server-log FILE       the staging server's JSON log covering the run. The harness
                   counts the `upstream_pool_timeout` events (one per upstream
                   connection-pool acquisition timeout, counted before it became
                   `query_timeout`) inside the run window it recorded (UTC, +-60 s for
                   clock skew). A log with no server record in the window is unknown,
                   never zero. Preferred: it is the method the tests check end to end.
  --server-metrics FILE   JSON {"pool_timeouts": <int>, "peak_rss_mb": <number>}
    pool_timeouts  the number of `upstream_pool_timeout` events the staging server
                   logged inside the run window, counted by hand, e.g.
                     grep -c '"event": "upstream_pool_timeout"' window.log
                   over a log CUT TO THE RUN WINDOW (and check the cut log is not
                   empty: no log is unknown, not 0). Or, if one process ran throughout,
                   the last in-window `pool_timeouts_total` minus a counter reading
                   taken BEFORE the run (the last such event before the window; 0 if
                   the log since process start has none). NOT the last minus the first
                   in-window event: the counter is incremented before each event is
                   logged, so one timeout would read as zero. Omit the key if unsure.
    peak_rss_mb    the server process's peak resident set during the run, sampled on
                   the staging host (e.g. every 10 s: ps -o rss= -p <pid>, in KiB; or the
                   container's memory metric), in MB
  Both are read after the run; give the pool-timeout count once (a log or the key).
  Without them those criteria are unknown and the verdict is NOT_ESTABLISHED, never
  PASS. To add the figures after the run:
    load_report.py --from-run run.json --server-log server.log \\
        --server-metrics server.json [--json final.json]

Verdicts and exit codes (only a complete gate run with every criterion known
and passing exits 0; --dry-run sends nothing, prints no verdict and exits 0 when
the plan fits, 2 when it does not; --from-run recomputes the verdict of a saved
run file, which it trusts as written):
  0 PASS             --target-url: cold + 1800 s x 50 workers + burst, all classes,
                     every criterion passes, server figures supplied and passing
                     in-process: the full grid (both rankings, every class, x1 and
                     x10, 20-300 ms, 50 workers, mixed) passes (OFFLINE MOCK, not the gate)
  1 FAIL             a measured criterion fails
  2                  refused target, plan or input; bad usage
  3 INVALID          not a measurement: stopped early (request budget, HTTP 429,
                     harness error), nothing sent, a requested phase or class missing,
                     the steady state shorter than requested
  4 DIAGNOSTIC       ran as asked, but asked for less than the gate (--cold-only, a
                     shorter --duration, fewer than 50 workers, --rate-per-minute,
                     --max-requests, no burst); in-process: no row fails, but the run
                     covers less than the full grid (--classes, --rankings,
                     --catalog-sizes, --latencies-ms, --gate-up-to-ms, --concurrency,
                     --mixed-calls 0); a failing row in such a run is still FAIL
  5 NOT_ESTABLISHED  everything measured passes; a criterion only the server or the
                     operator knows (pool timeouts, RSS, --fresh-server) is unknown
OFFLINE NUMBERS ARE NOT PRODUCTION EVIDENCE (see evidence/next/capacity-offline.md).
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import math
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("FTS_WARMER_ENABLED", "0")
os.environ.setdefault("ZEEKER_FULL_ACCESS_TOKEN", "")

DEFAULT_LATENCIES_MS = "20,50,100,200,300"


def _quiet_logs() -> None:
    import logging

    import structlog

    logging.disable(logging.CRITICAL)
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))


def run_in_process(a: argparse.Namespace) -> int:
    from tests.perf import capacity, capacity_report

    _quiet_logs()
    rankings = tuple(r for r in a.rankings.split(",") if r)
    unknown = [r for r in rankings if r not in capacity.RANKING_LABEL]
    if unknown or not rankings:
        print("REFUSED: --rankings takes " + ", ".join(capacity.RANKING_LABEL), file=sys.stderr)
        return 2
    classes = capacity.tool_classes(rankings=rankings, query=a.query)
    if a.classes:
        wanted = [w for w in a.classes.split(",") if w]
        unmatched = [w for w in wanted if not any(w in c.name for c in classes)]
        if unmatched or not wanted:
            # A requested class that cannot run is refused up front, never
            # silently dropped from a run that could then pass without it.
            print(
                f"REFUSED: {len(unmatched) or 'no'} --classes entr"
                f"{'y matches' if len(unmatched) == 1 else 'ies match'} no tool class",
                file=sys.stderr,
            )
            return 2
        classes = [c for c in classes if any(w in c.name for w in wanted)]
    kwargs = dict(
        latencies_ms=[float(v) for v in a.latencies_ms.split(",")],
        catalog_sizes=[int(v) for v in a.catalog_sizes.split(",")],
        concurrency=a.concurrency,
        cold_rounds=a.cold_rounds,
        warm_rounds=a.warm_rounds,
        mixed_calls=a.mixed_calls,
        progress=None if a.quiet else (lambda m: print(f"... {m}", file=sys.stderr)),
    )
    if a.virtual:
        suite = capacity.run_suite_virtual(classes, **kwargs)
    else:
        suite = asyncio.run(capacity.run_suite(classes, mode="real", **kwargs))
    print(capacity_report.render_markdown(suite, up_to_ms=a.gate_up_to_ms))
    status, _ = capacity_report.overall(suite, up_to_ms=a.gate_up_to_ms)
    if a.json:
        _write_json(a.json, capacity_report.suite_to_json(suite, up_to_ms=a.gate_up_to_ms))
    return capacity_report.exit_code(status)


def run_target(a: argparse.Namespace) -> int:
    import httpx
    from tests.perf import capacity_http as ch

    try:
        target = ch.check_target(a.target_url)
    except ch.TargetRefused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return ch.EXIT_REFUSED
    anonymous = ch.Limits.anonymous()
    limits = ch.Limits(
        a.limit_burst or anonymous.burst,
        a.limit_per_minute or anonymous.per_minute,
        a.limit_per_day or anonymous.per_day,
    )
    classes = ch.tool_classes(rankings=("legacy",), query=a.query, fetch_url=None)
    plan = ch.plan_quota(
        concurrency=a.concurrency,
        duration_s=0.0 if a.cold_only else a.duration,
        expected_latency_ms=a.expected_latency_ms,
        rate_per_minute=a.rate_per_minute,
        cold_requests=len(classes) + 1,
        burst_requests=0 if a.cold_only else a.burst,
        limits=limits,
    )
    print(plan.text(), file=sys.stderr)
    if plan.problems():
        return ch.EXIT_REFUSED
    if a.dry_run:
        return 0
    if a.catalog_size is None:
        print(
            "REFUSED: --catalog-size is required for a --target-url run: declare the catalog "
            "size the staging instance serves (1 or 10); it decides which refusal is expected",
            file=sys.stderr,
        )
        return ch.EXIT_REFUSED

    async def go() -> ch.HttpReport:
        timeout = httpx.Timeout(connect=5.0, read=30.0, write=5.0, pool=5.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await ch.run_http(
                client,
                target,
                plan,
                fresh_server=a.fresh_server,
                max_requests=a.max_requests,
                query=a.query,
                catalog_x=a.catalog_size,
            )

    report = asyncio.run(go())
    if a.server_metrics:
        try:
            report.server = ch.ServerFigures.load(a.server_metrics)
        except ch.BadServerFigures as exc:
            print(f"REFUSED: {exc}; the run's own findings follow", file=sys.stderr)
    if a.server_log:
        try:
            count = ch.load_pool_timeouts_from_log(
                a.server_log, start=report.window_start, end=report.window_end
            )
            report.server = report.server.with_pool_timeouts(count)
        except ch.BadServerFigures as exc:
            # A log that cannot be read, or a count given twice, leaves the count
            # UNKNOWN: a hand-typed figure never survives a contradicting log.
            report.server = dataclasses.replace(report.server, pool_timeouts=None)
            print(f"REFUSED: {exc}; the pool-timeout count is unknown", file=sys.stderr)
    print(ch.render_http_markdown(report))
    status, reasons = report.verdict()
    if a.json:
        _write_json(
            a.json,
            {
                "target": report.target,
                "verdict": status,
                "reasons": reasons,
                "run_findings": report.run_findings().to_dict(),
                "server_figures": report.server.to_dict(),
                "requested": {
                    "classes": list(report.requested_classes),
                    "concurrency": plan.concurrency,
                    "duration_s": plan.duration_s,
                    "burst_requests": plan.burst_requests,
                    "rate_per_minute": plan.rate_per_minute,
                    "max_requests": report.max_requests,
                    "fresh_server": report.fresh_server_declared,
                },
                "ran": {
                    "steady_ran": report.steady_ran,
                    "steady_elapsed_s": round(report.steady_elapsed_s, 1),
                    "burst_sent": report.burst_sent,
                    "burst_skipped_for": report.burst_skipped_for,
                    "harness_error": report.harness_error,
                },
                "catalog_x": report.catalog_x,
                "refused_by_design": list(report.refused_by_design),
                "window_utc": {"start": report.window_start, "end": report.window_end},
                "requests_sent": report.requests_sent,
                "stopped_for": report.stopped_for,
                "gate_rows": [
                    g.__dict__ | {"reasons": list(g.reasons)} for g in report.gate_rows()
                ],
            },
        )
    return ch.EXIT_CODES[status]


def run_from_file(a: argparse.Namespace) -> int:
    """Add the operator's server figures to a finished --target-url run."""
    from tests.perf import capacity_http as ch

    try:
        with open(a.from_run, encoding="utf-8") as f:
            saved = json.load(f)
        run = ch.Findings.from_dict(saved.get("run_findings") if isinstance(saved, dict) else None)
        server = ch.ServerFigures.load(a.server_metrics) if a.server_metrics else ch.ServerFigures()
        if a.server_log:
            window = saved.get("window_utc") or {}
            start, end = window.get("start"), window.get("end")
            if not all(isinstance(v, (int, float)) for v in (start, end)):
                raise ch.BadServerFigures(
                    "the run file has no recorded run window: cut the server log to the run "
                    "window and give the count with --server-metrics"
                )
            server = server.with_pool_timeouts(
                ch.load_pool_timeouts_from_log(a.server_log, start=start, end=end)
            )
    except (OSError, ValueError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return ch.EXIT_REFUSED
    status, reasons = ch.combine_verdict(run, server)
    print(f"## Verdict: {status}")
    print(f"- {ch.VERDICT_MEANING[status]}")
    print("\n".join(f"- {r}" for r in reasons))
    if a.json:
        _write_json(
            a.json,
            saved | {"verdict": status, "reasons": reasons, "server_figures": server.to_dict()},
        )
    return ch.EXIT_CODES[status]


def _write_json(path: str, data: dict) -> None:
    Path(path).write_text(json.dumps(data, indent=2) + "\n")


def _finite_positive(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("must be a finite number > 0")
    return value


def _finite_non_negative(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("must be a finite number >= 0")
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--json", help="write a machine-readable report to this path")
    p.add_argument("--concurrency", type=int, default=50)
    p.add_argument("--query", default="retention", help="search query (a stable, citable one)")
    g = p.add_argument_group("in-process (default)")
    g.add_argument(
        "--latencies-ms", default=DEFAULT_LATENCIES_MS, help="mock upstream latency per request"
    )
    g.add_argument(
        "--catalog-sizes", default="1,10", help="catalog multipliers (10 = 10x unrelated entries)"
    )
    g.add_argument("--rankings", default="legacy,bm25_rrf", help="search modes to measure")
    g.add_argument("--classes", help="comma-separated substrings; only matching classes")
    g.add_argument("--cold-rounds", type=int, default=1, help="cold bursts, each on fresh caches")
    g.add_argument("--warm-rounds", type=int, default=2, help="warm bursts")
    g.add_argument("--mixed-calls", type=int, default=100)
    g.add_argument(
        "--virtual", action="store_true", help="virtual clock: deterministic, CPU time not counted"
    )
    g.add_argument("--gate-up-to-ms", type=float, help="exit code judges only latencies up to this")
    g.add_argument("--quiet", action="store_true")
    t = p.add_argument_group("staging (--target-url): no production override exists")
    t.add_argument(
        "--target-url", help="staging server root, e.g. https://staging.example (required)"
    )
    t.add_argument(
        "--catalog-size",
        type=int,
        choices=(1, 10),
        help="the catalog size the staging instance serves (required for a run): at 10 the "
        "all-databases search must be refused with the over-cap scope literal; at 1 every "
        "refusal fails its class",
    )
    t.add_argument(
        "--duration",
        type=_finite_non_negative,
        default=1800.0,
        help="steady-state seconds (PRD: 1800)",
    )
    t.add_argument("--burst", type=int, default=20, help="simultaneous search-heavy requests")
    t.add_argument(
        "--rate-per-minute",
        type=_finite_positive,
        help="pace the steady state (a number > 0; default: full speed)",
    )
    t.add_argument(
        "--expected-latency-ms",
        type=_finite_positive,
        default=300.0,
        help="for the quota arithmetic only",
    )
    t.add_argument(
        "--limit-burst", type=int, help="declared burst limit of this runner (default: anonymous)"
    )
    t.add_argument(
        "--limit-per-minute", type=int, help="declared per-minute limit (default: anonymous)"
    )
    t.add_argument("--limit-per-day", type=int, help="declared per-day limit (default: anonymous)")
    t.add_argument("--max-requests", type=int, help="hard stop after this many requests")
    t.add_argument(
        "--fresh-server",
        action="store_true",
        help="the server was restarted just before: cold rows are cold",
    )
    t.add_argument(
        "--cold-only",
        action="store_true",
        help="only the cold-start samples (run after each restart)",
    )
    t.add_argument("--dry-run", action="store_true", help="print the quota arithmetic and exit")
    t.add_argument(
        "--server-metrics",
        metavar="FILE",
        help='the server\'s own figures for the run: {"pool_timeouts": N, "peak_rss_mb": M} '
        "(see above; read after the run; without it the verdict is NOT_ESTABLISHED)",
    )
    t.add_argument(
        "--server-log",
        metavar="FILE",
        help="the staging server's JSON log covering the run: the harness counts its "
        "`upstream_pool_timeout` events inside the recorded run window (+-60 s for clock "
        "skew); no server record in the window = unknown, never zero",
    )
    t.add_argument(
        "--from-run",
        metavar="RUN_JSON",
        help="no new run: combine a saved --target-url --json report with --server-metrics",
    )
    return p


def main() -> None:
    p = build_parser()
    a = p.parse_args()
    if a.from_run is not None:
        sys.exit(run_from_file(a))
    if a.target_url is None and (a.server_metrics or a.server_log):
        p.error(
            "--server-metrics and --server-log are for --target-url runs (in-process reads the "
            "server directly)"
        )
    sys.exit(run_target(a) if a.target_url is not None else run_in_process(a))


if __name__ == "__main__":
    main()
