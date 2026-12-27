"""Offline upstream-work benchmark (mock upstream; NOT production latency).

    uv run python scripts/perf/offline_bench.py --latency-ms 20 > table.md

Prints a markdown report: cold-cache dispatch counts per legacy call, then
p50/p95 at concurrency 1 and 50 on warm caches. Nothing is asserted here; the
asserted baseline is tests/test_contract_dispatch.py.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("FTS_WARMER_ENABLED", "0")
os.environ.setdefault("ZEEKER_FULL_ACCESS_TOKEN", "")


async def _main(latency_ms: float, calls_c1: int, calls_c50: int) -> str:
    from tests.perf.bench import representative, run_cold, run_load

    lat = latency_ms / 1000
    lines = [
        "| scenario | cold upstream requests | cold wall ms |",
        "|---|---:|---:|",
    ]
    for sc in representative():
        reqs, wall = await run_cold(sc, latency_s=lat)
        lines.append(f"| {sc.name} | {reqs} | {wall:.0f} |")
    lines += [
        "",
        "| scenario | concurrency | calls | upstream req/call (warm) "
        "| peak in-flight upstream | p50 ms | p95 ms |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for sc in representative():
        for conc, n in ((1, calls_c1), (50, calls_c50)):
            r = await run_load(sc, concurrency=conc, calls=n, latency_s=lat)
            lines.append(
                f"| {sc.name} | {conc} | {n} | {r.upstream_requests_per_call:.2f} | "
                f"{r.peak_in_flight} | {r.p50_ms:.0f} | {r.p95_ms:.0f} |"
            )
    return "\n".join(lines)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--latency-ms", type=float, default=20.0)
    p.add_argument("--calls-c1", type=int, default=20)
    p.add_argument("--calls-c50", type=int, default=100)
    a = p.parse_args()
    import logging

    logging.disable(logging.CRITICAL)
    print(asyncio.run(_main(a.latency_ms, a.calls_c1, a.calls_c50)))


if __name__ == "__main__":
    main()
