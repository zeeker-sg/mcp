"""Rendering and verdict for a capacity `Suite` (see tests/perf/capacity.py).

Pure functions over the suite: markdown for a human, a JSON-able dict for a
machine, and one overall verdict. No I/O.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tests.perf.capacity import (
    GATE_COMPLETE_RATE,
    GATE_P50_MS,
    GATE_P95_MS,
    GATE_RSS_MB,
    SCOPE_CAPPED_AT_GROWTH,
    GateRow,
    RunResult,
    Suite,
    breaking_latency,
    gate_rows,
    rss_verdict,
)

CAVEAT = (
    "OFFLINE MOCK NUMBERS, NOT PRODUCTION EVIDENCE: an in-process mock upstream with a fixed "
    "sleep per request. They do not show production latency percentiles, real memory, real "
    "connection-pool behaviour, proxy behaviour or the 30-minute staging soak."
)


def all_rows(suite: Suite, *, up_to_ms: float | None = None) -> list[GateRow]:
    rows = gate_rows([*suite.results, *suite.mixed])
    return [r for r in rows if up_to_ms is None or r.latency_ms <= up_to_ms]


def _evaluated(rows: Sequence[GateRow], results: Sequence[RunResult]) -> list[GateRow]:
    """Rows that count: a scope the plan cap refuses by design is not a failure."""
    by_design = {(r.cls, r.catalog_x, r.latency_ms) for r in results if r.refused_by_design}
    return [r for r in rows if (r.cls, r.catalog_x, r.latency_ms) not in by_design]


def verdict(suite: Suite, *, up_to_ms: float | None = None) -> tuple[bool, list[str]]:
    """Overall PASS/FAIL and the reasons. Strict: every evaluated class, phase,
    catalog size and latency (up to `up_to_ms`) must pass, every stability
    check must hold, nothing may be left undrained, the browse path must make
    no per-table call."""
    results = [*suite.results, *suite.mixed]
    rows = _evaluated(all_rows(suite, up_to_ms=up_to_ms), results)
    failing = [r for r in rows if not r.passed]
    why: list[str] = []
    if not rows:
        why.append("no class/phase row was evaluated: nothing was measured against the gate")
    # Defence in depth for the shared refusal rule: only the over-cap scope at a
    # grown catalog may be exempt; any other exemption is a failure of its class.
    wrongly_exempt = sorted(
        {
            r.cls
            for r in results
            if r.refused_by_design
            and not (r.catalog_x > 1 and r.cls.split("@")[0] == SCOPE_CAPPED_AT_GROWTH)
        }
    )
    if wrongly_exempt:
        why.append("refusals exempted outside the over-cap scope: " + ", ".join(wrongly_exempt))
    # Every requested class ran at every requested size and latency (or is the
    # one expected refusal): a subset that ran cannot pass for the whole request.
    ran = {(r.cls, r.catalog_x, round(r.latency_ms, 6)) for r in suite.results}
    missing = sorted(
        {
            name
            for name in suite.requested_classes
            for size in suite.catalog_sizes
            for lat in suite.latencies_ms
            if (up_to_ms is None or lat <= up_to_ms) and (name, size, round(lat, 6)) not in ran
        }
    )
    if missing:
        why.append("requested classes that did not run: " + ", ".join(missing))
    if failing:
        classes = sorted({r.cls for r in failing})
        why.append(
            f"{len(failing)} of {len(rows)} class/phase rows fail the gate: " + ", ".join(classes)
        )
    bad = [c for c in suite.stability if not c.passed]
    if bad:
        why.append(f"{len(bad)} catalog-growth stability checks changed")
    for size, probe in suite.browse.items():
        if probe["per_table_requests"]:
            why.append(f"browse path made per-table requests at catalog x{size}")
    if any(not r.cancel.drained for r in results):
        why.append("limiter not drained after cancellations")
    return not why, why


def _cell(r: GateRow) -> str:
    return f"{'PASS' if r.passed else 'FAIL'} {r.p50_ms:.0f}/{r.p95_ms:.0f}"


def gate_table(suite: Suite, *, phase: str, catalog_x: int, mixed: bool = False) -> str:
    """Class x latency: PASS/FAIL p50/p95 (ms), plus where the class first fails."""
    pool = suite.mixed if mixed else suite.results
    rows = gate_rows(pool)
    by_design = {r.cls for r in pool if r.refused_by_design and r.catalog_x == catalog_x}
    classes = list(dict.fromkeys(r.cls for r in rows if r.catalog_x == catalog_x))
    head = (
        "| class | "
        + " | ".join(f"{lat:g} ms" for lat in suite.latencies_ms)
        + " | first fails at |"
    )
    lines = [head, "|---|" + "---|" * (len(suite.latencies_ms) + 1)]
    for cls in classes:
        if cls in by_design:
            lines.append(
                f"| {cls} | "
                + " | ".join("refused by design" for _ in suite.latencies_ms)
                + " | n/a |"
            )
            continue
        cells = []
        for lat in suite.latencies_ms:
            row = next(
                (
                    r
                    for r in rows
                    if r.cls == cls
                    and r.catalog_x == catalog_x
                    and r.latency_ms == lat
                    and r.phase == phase
                ),
                None,
            )
            cells.append(_cell(row) if row else "-")
        sized = [r for r in rows if r.catalog_x == catalog_x]
        first = breaking_latency(sized, cls, phase=phase)
        lines.append(
            f"| {cls} | " + " | ".join(cells) + f" | {'-' if first is None else f'{first:g} ms'} |"
        )
    return "\n".join(lines)


def detail_table(suite: Suite, *, catalog_x: int, latency_ms: float, mixed: bool = False) -> str:
    pool = suite.mixed if mixed else suite.results
    lines = [
        "| class | phase | n | complete | incorrect | partial | refused | errored | cancelled "
        "| p50 / p95 / max ms | upstream req/call (cold, warm) | peak in-flight | queue peak* | pool timeouts | drained |",  # noqa: E501
        "|---|---|---:|---:|---:|---:|---:|---|---:|---|---|---:|---:|---:|---|",
    ]
    for r in pool:
        if r.catalog_x != catalog_x or r.latency_ms != latency_ms or r.refused_by_design:
            continue
        for phase, s in (("cold", r.cold), ("warm", r.warm), ("cancel", r.cancel)):
            if not s.n:
                continue
            errs = ", ".join(f"{k}:{v}" for k, v in sorted(s.errored.items())) or "0"
            lat = f"{s.p50_ms:.0f} / {s.p95_ms:.0f} / {s.max_ms:.0f}" if s.lat_ms else "-"
            req = f"{r.requests_cold_call}, {r.requests_warm_call}" if phase == "warm" else ""
            lines.append(
                f"| {r.cls} | {phase} | {s.n} | {s.complete} | {s.incorrect} | {s.partial} "
                f"| {s.refused} | {errs} | {s.cancelled} | {lat} | {req} | {s.peak_in_flight} "
                f"| {s.peak_queued_sampled} | {s.pool_timeouts + s.server_pool_timeouts} "
                f"| {'yes' if s.drained else 'NO'} |"
            )
    return "\n".join(lines)


def stability_table(suite: Suite) -> str:
    lines = ["| class | what | 1x | grown | |", "|---|---|---:|---:|---|"]
    for c in suite.stability:
        lines.append(
            f"| {c.cls} | {c.what} | {c.base} | {c.grown} | {'same' if c.passed else 'CHANGED'} |"
        )
    return "\n".join(lines)


def render_markdown(suite: Suite, *, up_to_ms: float | None = None) -> str:
    ok, why = verdict(suite, up_to_ms=up_to_ms)
    peak = max((r.rss_peak_kb for r in [*suite.results, *suite.mixed]), default=0)
    rss_ok, rss_text = rss_verdict(peak)
    sizes = ", ".join(
        f"x{k}: {v['collections']} collections / {v['tables']} tables"
        for k, v in suite.catalog_counts.items()
    )
    out = [
        f"**{CAVEAT}**",
        "",
        f"- clock: {suite.mode} ({'virtual: queueing and limiter model only, CPU time not counted' if suite.mode == 'virtual' else 'real time: includes this machine CPU for 50 concurrent in-process calls'})",  # noqa: E501
        f"- concurrency {suite.concurrency}, mock upstream latency per request: "
        + ", ".join(f"{v:g} ms" for v in suite.latencies_ms),
        f"- catalogs: {sizes}",
        f"- gate (PRD section 6, Capacity): p50 < {GATE_P50_MS:.0f} ms, p95 < {GATE_P95_MS:.0f} ms, "  # noqa: E501
        f">= {GATE_COMPLETE_RATE:.1%} complete and correct per class, zero pool timeouts, "
        "everything drained",
        "",
    ]
    for size in suite.catalog_sizes:
        for phase in ("warm", "cold"):
            out += [
                f"### Gate, {phase}, catalog x{size} (cell: verdict p50/p95 ms)",
                "",
                gate_table(suite, phase=phase, catalog_x=size),
                "",
            ]
        if suite.mixed:
            out += [
                f"### Gate, mixed workload (warm), catalog x{size}",
                "",
                gate_table(suite, phase="warm", catalog_x=size, mixed=True),
                "",
            ]
    if suite.stability:
        out += [
            "### Catalog growth: one approved collection stays the same",
            "",
            stability_table(suite),
            "",
        ]
    for size, probe in suite.browse.items():
        out.append(
            f"- browse path (list_databases + list_tables of every database), catalog x{size}: "
            f"{probe['requests']} upstream requests {probe['kinds']}, per-table requests: {probe['per_table_requests']}"  # noqa: E501
        )
    out += [
        "",
        f"- RSS: {rss_text} ({'ok' if rss_ok else 'over'} against {GATE_RSS_MB:.0f} MB, indicative only)",  # noqa: E501
        "- pool timeouts: read from the server's own upstream client (counted before the "
        "timeout is translated to `query_timeout`); MockTransport has no connection pool, so "
        "offline they are 0 unless injected. The staging figure must come from the server's "
        "`upstream_pool_timeout` log events (see --server-metrics)",
        "- queue peak* is sampled when an upstream request starts or ends: a lower bound",
        "",
        f"## Verdict: {'PASS' if ok else 'FAIL'}",
    ]
    out += [f"- {w}" for w in why]
    out += [f"- note: {n}" for n in suite.notes]
    out.append(f"- {CAVEAT}")
    return "\n".join(out)


def suite_to_json(suite: Suite, *, up_to_ms: float | None = None) -> dict[str, Any]:
    ok, why = verdict(suite, up_to_ms=up_to_ms)
    return {
        "caveat": CAVEAT,
        "mode": suite.mode,
        "concurrency": suite.concurrency,
        "latencies_ms": suite.latencies_ms,
        "catalog_sizes": suite.catalog_sizes,
        "catalog_counts": suite.catalog_counts,
        "gate": {
            "p50_ms": GATE_P50_MS,
            "p95_ms": GATE_P95_MS,
            "complete_rate": GATE_COMPLETE_RATE,
            "rss_mb": GATE_RSS_MB,
        },
        "results": [r.to_dict() for r in suite.results],
        "mixed": [r.to_dict() for r in suite.mixed],
        "gate_rows": [g.__dict__ | {"reasons": list(g.reasons)} for g in all_rows(suite)],
        "stability": [
            {"class": c.cls, "what": c.what, "base": c.base, "grown": c.grown, "same": c.passed}
            for c in suite.stability
        ],
        "browse": suite.browse,
        "passed": ok,
        "reasons": why,
        "notes": list(suite.notes),
    }
