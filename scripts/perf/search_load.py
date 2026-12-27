"""Offline search-burst tables (mock upstream; NOT production latency).

    uv run python scripts/perf/search_load.py > tables.md

For each ranking mode prints, at 20/50/100/150/200/300 ms per upstream
request and warm metadata caches:

  * 50 concurrent default searches
  * 50 concurrent searches of every database (the broadest legacy scope)
  * 30 searches + 20 direct lookups at once

Each search is classified complete / partial / errored / shed; see
tests/perf/load.py. Nothing is asserted here; the asserted behaviour is in
tests/test_search_load.py.

By default the bursts run in real time (CPU time and scheduling jitter
included). `--virtual` runs them on the virtual clock the tests use:
exactly reproducible, latencies are multiples of the per-request latency.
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

LATENCIES_MS = (20, 50, 100, 150, 200, 300)


def _main(modes: list[str], latencies: list[int], virtual: bool) -> str:
    import logging

    import structlog
    from tests.perf.load import ALL_DATABASES, run_burst, table_header
    from tests.perf.virtual_clock import run_virtual, virtual_now

    from mcp_zeeker import config

    # The app configures structlog on import; silence it afterwards so the
    # report is the only thing on stdout.
    logging.disable(logging.CRITICAL)
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))

    lines: list[str] = []
    for mode in modes:
        config.SEARCH_RANKING = mode
        for title, kwargs, mixed in (
            ("50 concurrent default searches", {"searches": 50}, False),
            (
                "50 concurrent searches of all six databases",
                {"searches": 50, "search_args": ALL_DATABASES},
                False,
            ),
            ("30 default searches + 20 direct lookups", {"searches": 30, "direct": 20}, True),
        ):
            if virtual:
                rows = [
                    run_virtual(
                        lambda ms=ms, kw=kwargs: run_burst(
                            latency_s=ms / 1000, clock=virtual_now, **kw
                        )
                    )
                    for ms in latencies
                ]
            else:
                rows = [asyncio.run(run_burst(latency_s=ms / 1000, **kwargs)) for ms in latencies]
            lines += [
                "",
                f"SEARCH_RANKING={mode} — {title} "
                f"({rows[0].upstream_requests // max(1, rows[0].searches + rows[0].direct)} "
                "upstream requests per call, warm)",
                "",
                table_header(mixed=mixed),
                *(r.row() for r in rows),
            ]
    return "\n".join(lines)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--modes", default="legacy,bm25_rrf")
    p.add_argument("--latencies-ms", default=",".join(str(v) for v in LATENCIES_MS))
    p.add_argument("--virtual", action="store_true", help="virtual clock (deterministic)")
    a = p.parse_args()
    print(_main(a.modes.split(","), [int(v) for v in a.latencies_ms.split(",")], a.virtual))


if __name__ == "__main__":
    main()
