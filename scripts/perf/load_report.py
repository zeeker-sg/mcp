"""Capacity report for the real tools (PRD section 6 "Capacity" gate, PERF-1).

Two modes, one workload, one verification, one gate:

  In-process (default; nothing leaves the machine, no port is bound):
    uv run python scripts/perf/load_report.py --latencies-ms 20,50,100,200 \\
        --json capacity.json > capacity.md
    uv run python scripts/perf/load_report.py --virtual     # deterministic

  Against a STAGING server over the deployed transport (you run this; CI never does):
    uv run python scripts/perf/load_report.py --target-url https://staging.example \\
        --duration 1800 --concurrency 50 --burst 20 --fresh-server \\
        --limit-burst 200 --limit-per-minute 20000 --limit-per-day 1000000 --json out.json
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
X-Soak-Bypass, never retries, and stops on the first HTTP 429 (the run is then
INVALID: it measured the limiter). It prints the quota arithmetic first and
refuses a plan the declared limits cannot carry. Isolate capacity from the
anonymous per-IP quotas with a staging instance that gives this runner its own
allowance (PRD: "independent test identities or a private load harness"), and
declare that instance's limits with --limit-*.

Exit code: 0 PASS, 1 FAIL, 2 refused / bad usage, 3 INVALID (throttled).
OFFLINE NUMBERS ARE NOT PRODUCTION EVIDENCE (see evidence/next/capacity-offline.md).
"""

from __future__ import annotations

import argparse
import asyncio
import json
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
    classes = capacity.tool_classes(rankings=rankings, query=a.query)
    if a.classes:
        wanted = a.classes.split(",")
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
    ok, _ = capacity_report.verdict(suite, up_to_ms=a.gate_up_to_ms)
    if a.json:
        Path(a.json).write_text(
            json.dumps(capacity_report.suite_to_json(suite, up_to_ms=a.gate_up_to_ms), indent=2)
            + "\n"
        )
    return 0 if ok else 1


def run_target(a: argparse.Namespace) -> int:
    import httpx
    from tests.perf import capacity_http as ch

    try:
        target = ch.check_target(a.target_url)
    except ch.TargetRefused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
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
        return 2
    if a.dry_run:
        return 0

    async def go() -> ch.HttpReport:
        timeout = httpx.Timeout(connect=5.0, read=30.0, write=5.0, pool=5.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            probe = None
            token = os.environ.get("SOAK_BYPASS_TOKEN") if a.rss_from_admin_metrics else None
            if token:
                from scripts.soak.rss_sampler import rss_kb_from_remote

                async def probe():  # noqa: ANN202 — only ever sent to /admin/metrics
                    return await rss_kb_from_remote(client, target.base_url, token)

            return await ch.run_http(
                client,
                target,
                plan,
                fresh_server=a.fresh_server,
                max_requests=a.max_requests,
                rss_probe=probe,
                query=a.query,
            )

    report = asyncio.run(go())
    print(ch.render_http_markdown(report))
    status, reasons = report.verdict()
    if a.json:
        Path(a.json).write_text(
            json.dumps(
                {
                    "target": report.target,
                    "verdict": status,
                    "reasons": reasons,
                    "requests_sent": report.requests_sent,
                    "stopped_for": report.stopped_for,
                    "gate_rows": [
                        g.__dict__ | {"reasons": list(g.reasons)} for g in report.gate_rows()
                    ],
                },
                indent=2,
            )
            + "\n"
        )
    return {"PASS": 0, "FAIL": 1, "INVALID": 3}[status]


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
        "--duration", type=float, default=1800.0, help="steady-state seconds (PRD: 1800)"
    )
    t.add_argument("--burst", type=int, default=20, help="simultaneous search-heavy requests")
    t.add_argument(
        "--rate-per-minute", type=float, help="pace the steady state (default: full speed)"
    )
    t.add_argument(
        "--expected-latency-ms", type=float, default=300.0, help="for the quota arithmetic only"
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
        "--rss-from-admin-metrics",
        action="store_true",
        help="poll /admin/metrics with $SOAK_BYPASS_TOKEN (read-out only)",
    )
    return p


def main() -> None:
    a = build_parser().parse_args()
    sys.exit(run_target(a) if a.target_url is not None else run_in_process(a))


if __name__ == "__main__":
    main()
