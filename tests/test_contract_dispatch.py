"""Test C: deterministic upstream dispatch-count baseline for legacy calls (PERF-1).

For each representative legacy call, the number of upstream requests (cold caches,
then warm caches) and the multiset of upstream paths (database/table only) must
equal the recorded baseline. Later PRs must not increase these; a justified
change needs an entry in tests/fixtures/contract/expected_corrections.json.
"""

from __future__ import annotations

import pytest

from tests.perf.contract import expected_golden
from tests.perf.harness import SCENARIOS, legacy_env, measure

BASELINE = expected_golden("dispatch_counts.json")


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
async def test_dispatch_counts_match_baseline(scenario):
    async with legacy_env(failures=scenario.failures) as env:
        _, cold = await measure(env, scenario.calls)
        _, warm = await measure(env, scenario.calls)
    want = BASELINE[scenario.name]
    assert cold.requests == want["cold"]["requests"], "cold-cache upstream request count changed"
    assert sorted(cold.paths) == want["cold"]["paths"]
    assert warm.requests == want["warm"]["requests"], "warm-cache upstream request count changed"
    assert sorted(warm.paths) == want["warm"]["paths"]
    assert warm.requests <= cold.requests


def test_baseline_records_no_query_text():
    for entry in BASELINE.values():
        for phase in ("cold", "warm"):
            assert all("?" not in p and p.startswith("/") for p in entry[phase]["paths"])
