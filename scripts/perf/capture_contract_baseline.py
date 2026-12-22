"""Capture the legacy contract fixtures (tools, prompts, wire payloads, errors, dispatch counts).

Run ONCE against a pristine checkout of commit 3171d2f. It refuses to overwrite
anything: the output directory must not exist. The committed
tests/fixtures/contract/legacy_3171d2f/ must never be regenerated -- intentional
corrections go in tests/fixtures/contract/expected_corrections.json instead
(see tests/fixtures/contract/README.md).

    uv run python scripts/perf/capture_contract_baseline.py <new-output-dir>
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("FTS_WARMER_ENABLED", "0")
os.environ.setdefault("ZEEKER_FULL_ACCESS_TOKEN", "")  # offline default => SEARCH_RANKING=legacy


class _MP:
    """Minimal monkeypatch stand-in (setattr only) so capture works outside pytest."""

    def setattr(self, target, name, value):
        setattr(target, name, value)


async def _main(out: Path) -> None:
    from tests.perf.contract import capture_payloads, capture_prompts, capture_tools
    from tests.perf.harness import dump_json, legacy_env

    async with legacy_env() as env:
        files = {
            "tools.json": await capture_tools(env.client),
            "prompts.json": await capture_prompts(env.client),
        }
    files.update(await capture_payloads(_MP()))
    for rel, obj in files.items():
        path = out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as fh:
            fh.write(dump_json(obj))
    print(f"wrote {len(files)} files under {out}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New directory (must not exist)")
    args = parser.parse_args()
    if args.output.exists():
        parser.error(f"{args.output} already exists; refusing to overwrite frozen fixtures")
    asyncio.run(_main(args.output))


if __name__ == "__main__":
    main()
