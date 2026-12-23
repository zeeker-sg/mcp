"""SRCH-2 — one outcome per planned target (executor and coverage builder).

Unit-level: `core.search.execute_plan` is driven with a stub Datasette
client, `core.search_coverage` and the envelope models are exercised as
pure code. The wire-level scenarios are in
tests/tools/test_search_coverage.py.
"""

from __future__ import annotations

import asyncio
import itertools

import pytest
from pydantic import ValidationError

from mcp_zeeker import config
from mcp_zeeker.core import search as core_search
from mcp_zeeker.core.datasette_client import (
    DatasetteClient,
    QueryTimeoutError,
    UpstreamCallFailed,
)
from mcp_zeeker.core.envelope import Coverage, CoverageCompleted, CoverageGap, Envelope, Pagination
from mcp_zeeker.core.search import (
    ChannelClosed,
    GapReason,
    NextAction,
    RecordTarget,
    ResolvedTarget,
    TargetStatus,
    UncitableRecord,
    execute_plan,
)
from mcp_zeeker.core.search_coverage import build_coverage, outcome_counts
from mcp_zeeker.core.search_plan import Channel, PlanTarget, SearchPlan, Selector

pytestmark = pytest.mark.strict_fts_index

MARKER = "UPSTREAM_TEXT_MARKER_2e9c"
PREVIEW = {"title": "title", "url": "source_url", "date": None, "summary": None}


def _target(table: str, channel: Channel = Channel.RECORD) -> PlanTarget:
    return PlanTarget("test-collection", "sglawwatch", table, channel)


def _open(table: str, *, total_key: str | None = "default") -> ResolvedTarget:
    return ResolvedTarget(
        _target(table),
        record=RecordTarget(table, PREVIEW, f"{table}_fts", ("title",)),
        queryable=True,
        total_key=f"sglawwatch.{table}" if total_key == "default" else total_key,
    )


def _closed(table: str, cause: ChannelClosed, *, queryable: bool = True) -> ResolvedTarget:
    return ResolvedTarget(_target(table), closed=cause, queryable=queryable)


def _plan(resolved) -> SearchPlan:
    return SearchPlan(
        revision="rev-1",
        selector=Selector.COLLECTIONS,
        collections=("test-collection",),
        channels=(Channel.RECORD,),
        targets=tuple(r.target for r in resolved),
    )


class StubClient:
    """Answers `get_table_rows` per table: a dict payload, an exception to
    raise, or "hang" (never answers)."""

    def __init__(self, answers: dict) -> None:
        self.answers = answers
        self.asked: list[str] = []

    async def get_table_rows(self, database, table, params):
        self.asked.append(table)
        answer = self.answers[table]
        if answer == "hang":
            # Never answers; the fan-out budget must cancel it. Bounded so a
            # regression fails the test (the target then fails as `timeout`,
            # not `deadline`) instead of stalling CI.
            await asyncio.wait_for(asyncio.Event().wait(), timeout=30)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _rows(n: int, *, total=..., truncated: bool = False) -> dict:
    return {
        "rows": [{"title": f"t{i}", "source_url": f"https://example.test/{i}"} for i in range(n)],
        "truncated": truncated,
        "filtered_table_rows_count": n if total is ... else total,
    }


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setattr(config, "SEARCH_RANKING", "legacy")
    monkeypatch.setattr(config, "SEARCH_FAN_OUT_TIMEOUT_S", 0.05)

    async def _run(resolved, answers, limit=10):
        client = StubClient(answers)
        token = DatasetteClient.bind(client)
        try:
            order = [r for r in resolved if r.executable]
            result = await execute_plan('"x"', resolved, order, limit)
        finally:
            DatasetteClient.reset(token)
        return result, client

    return _run


# ---------------------------------------------------------------------------
# Totality
# ---------------------------------------------------------------------------


async def test_every_planned_target_gets_exactly_one_outcome_in_plan_order(run) -> None:
    resolved = [
        _open("ok"),
        _closed("no_index", ChannelClosed.INDEX_MISSING),
        _open("boom"),
        _open("slow"),
        _closed("gone", ChannelClosed.SOURCE_MISSING, queryable=False),
        _open("empty"),
    ]
    result, client = await run(
        resolved,
        {
            "ok": _rows(2),
            "boom": UpstreamCallFailed(f"upstream 500 {MARKER}", status=500),
            "slow": "hang",
            "empty": _rows(0),
        },
    )
    assert [o.target for o in result.outcomes] == [r.target for r in resolved]
    assert [(o.status, o.reason, o.next) for o in result.outcomes] == [
        (TargetStatus.COMPLETED, None, None),
        (TargetStatus.SKIPPED, GapReason.INDEX_MISSING, NextAction.QUERY_TABLE),
        (TargetStatus.FAILED, GapReason.UPSTREAM_ERROR, NextAction.RETRY_LATER),
        (TargetStatus.FAILED, GapReason.DEADLINE, NextAction.NARROW_SCOPE),
        (TargetStatus.SKIPPED, GapReason.SOURCE_MISSING, NextAction.RETRY_LATER),
        (TargetStatus.COMPLETED, None, None),
    ]
    assert sorted(client.asked) == ["boom", "empty", "ok", "slow"], "closed targets never asked"
    assert [o.hits for o in result.outcomes] == [2, None, None, None, None, 0]
    assert result.upstream_total_hits == {"sglawwatch.ok": 2, "sglawwatch.empty": 0}
    assert len(result.gaps) == 4 and len(result.completed) == 2
    assert [h.target for h in result.hits] == [_target("ok")] * 2


async def test_cancelled_target_is_a_failure_never_a_zero_and_never_a_400(run) -> None:
    """WR-260829: a target still in flight at the budget is counted failed;
    it has no hits and no HTTP status, so it can never be read as an empty
    result or as an FTS5 syntax error."""
    resolved = [_open("a"), _open("b")]
    result, _ = await run(resolved, {"a": "hang", "b": "hang"})
    assert [o.status for o in result.outcomes] == [TargetStatus.FAILED] * 2
    assert {o.reason for o in result.outcomes} == {GapReason.DEADLINE}
    assert all(o.hits is None and o.http_status is None for o in result.outcomes)
    assert result.upstream_total_hits == {} and result.hits == ()
    assert not result.completed


async def test_an_empty_executable_plan_dispatches_nothing_and_completes_nothing(run) -> None:
    resolved = [
        _closed("a", ChannelClosed.INDEX_UNCONFINED),
        _closed("b", ChannelClosed.METADATA_UNAVAILABLE),
        _closed("c", ChannelClosed.PREVIEW_UNRESOLVABLE),
    ]
    result, client = await run(resolved, {})
    assert client.asked == []
    assert [o.reason for o in result.outcomes] == [
        GapReason.INDEX_MISSING,  # an unconfined index reads publicly as "no reviewed index"
        GapReason.METADATA_UNAVAILABLE,
        GapReason.PREVIEW_UNRESOLVABLE,
    ]
    assert [o.next for o in result.outcomes] == [
        NextAction.QUERY_TABLE,
        NextAction.RETRY_LATER,
        NextAction.QUERY_TABLE,
    ]
    assert not result.completed


@pytest.mark.parametrize(
    ("error", "reason", "status"),
    [
        (UpstreamCallFailed(f"upstream 400 {MARKER}", status=400), GapReason.UPSTREAM_ERROR, 400),
        (UpstreamCallFailed(f"upstream 503 {MARKER}", status=503), GapReason.UPSTREAM_ERROR, 503),
        (UpstreamCallFailed(f"connect error {MARKER}"), GapReason.UPSTREAM_ERROR, None),
        (QueryTimeoutError(f"timed out {MARKER}"), GapReason.TIMEOUT, None),
        (ValueError(f"not json {MARKER}"), GapReason.UPSTREAM_ERROR, None),
        (UnicodeEncodeError("utf-8", "\udc80", 0, 1, MARKER), GapReason.UPSTREAM_ERROR, None),
    ],
)
async def test_failure_reason_comes_from_the_error_type_not_its_text(
    run, error, reason, status
) -> None:
    result, _ = await run([_open("a"), _open("b")], {"a": error, "b": _rows(1)})
    failed = result.outcomes[0]
    assert (failed.status, failed.reason, failed.http_status) == (
        TargetStatus.FAILED,
        reason,
        status,
    )
    coverage = build_coverage(_plan([_open("a"), _open("b")]), result)
    assert MARKER not in coverage.model_dump_json()
    assert MARKER not in repr(result.outcomes)


async def test_malformed_answers_fail_the_target_instead_of_escaping(run) -> None:
    result, _ = await run([_open("a"), _open("b")], {"a": ["not", "a", "dict"], "b": _rows(1)})
    assert result.outcomes[0].reason is GapReason.UPSTREAM_ERROR
    assert result.outcomes[1].completed


def test_uncitable_record_reason() -> None:
    assert core_search._failure_reason(UncitableRecord()) is GapReason.UNCITABLE_RECORD


def test_next_action_table() -> None:
    """`next` is a public operation or retry_later. query_table is offered
    only when the table itself can be queried right now."""
    table = {
        (reason, queryable): core_search._next_action(reason, queryable)
        for reason, queryable in itertools.product(GapReason, (True, False))
    }
    for reason in GapReason:
        if reason in (GapReason.INDEX_MISSING, GapReason.PREVIEW_UNRESOLVABLE):
            assert table[(reason, True)] is NextAction.QUERY_TABLE
            assert table[(reason, False)] is NextAction.RETRY_LATER
        elif reason is GapReason.DEADLINE:
            assert table[(reason, True)] is table[(reason, False)] is NextAction.NARROW_SCOPE
        else:
            assert table[(reason, True)] is table[(reason, False)] is NextAction.RETRY_LATER
    assert set(core_search._SKIP_REASONS) == set(ChannelClosed)


# ---------------------------------------------------------------------------
# Totals and `limited`
# ---------------------------------------------------------------------------


async def test_totals_only_for_completed_publicly_named_targets_with_a_known_count(run) -> None:
    resolved = [
        _open("known"),
        _open("unknown"),
        _open("unnamed", total_key=None),  # no public name to report under
        _open("failed"),
    ]
    result, _ = await run(
        resolved,
        {
            "known": _rows(1, total=40),
            "unknown": _rows(1, total=None),
            "unnamed": _rows(1),
            "failed": UpstreamCallFailed("x", status=500),
        },
    )
    assert result.upstream_total_hits == {"sglawwatch.known": 40}
    assert [o.hits for o in result.outcomes] == [40, None, 1, None]
    assert result.outcomes[1].completed, "an unknown count is still a completed target"


@pytest.mark.parametrize(
    ("answers", "limit", "limited"),
    [
        ({"a": _rows(2), "b": _rows(2)}, 10, False),
        ({"a": _rows(0), "b": _rows(0)}, 10, False),
        ({"a": _rows(2), "b": _rows(2)}, 3, True),  # ranking clips
        ({"a": _rows(2, total=9), "b": _rows(2)}, 10, True),  # more matches than fetched
        ({"a": _rows(2, truncated=True), "b": _rows(2)}, 10, True),  # upstream capped
        ({"a": _rows(2, total=None), "b": _rows(2)}, 10, True),  # cannot establish
        ({"a": _rows(2), "b": UpstreamCallFailed("x", status=500)}, 10, False),
    ],
)
async def test_limited(run, answers, limit, limited) -> None:
    resolved = [_open("a"), _open("b")]
    result, _ = await run(resolved, answers, limit)
    assert result.limited is limited
    assert len(result.hits) <= limit
    assert build_coverage(_plan(resolved), result).limited is limited


# ---------------------------------------------------------------------------
# Coverage builder and monitoring counts
# ---------------------------------------------------------------------------


async def test_build_coverage_and_counts(run) -> None:
    resolved = [
        _open("ok"),
        _closed("no_index", ChannelClosed.INDEX_MISSING),
        _open("boom"),
    ]
    result, _ = await run(resolved, {"ok": _rows(0), "boom": QueryTimeoutError("x")})
    coverage = build_coverage(_plan(resolved), result)
    assert coverage.model_dump(mode="json") == {
        "version": 1,
        "revision": "rev-1",
        "collections": ["test-collection"],
        "channels": ["record"],
        "query_status": "partial",
        "limited": False,
        "targets": [
            {
                "collection": "test-collection",
                "table": "ok",
                "channel": "record",
                "status": "completed",
                "hits": 0,
            },
            {
                "collection": "test-collection",
                "table": "no_index",
                "channel": "record",
                "status": "skipped",
                "reason": "index_missing",
                "next": "query_table",
            },
            {
                "collection": "test-collection",
                "table": "boom",
                "channel": "record",
                "status": "failed",
                "reason": "timeout",
                "next": "retry_later",
            },
        ],
    }
    counts = outcome_counts(result)
    assert tuple(counts) == config.SEARCH_OUTCOMES_FIELDS[3:]
    assert counts["planned"] == 3
    assert (counts["completed"], counts["skipped"], counts["failed"]) == (1, 1, 1)
    assert counts["index_missing"] == 1 and counts["timeout"] == 1
    assert sum(counts[r.value] for r in GapReason) == 2


async def test_coverage_is_never_built_without_a_completed_target_or_for_another_plan(run) -> None:
    resolved = [_open("a")]
    nothing, _ = await run(resolved, {"a": UpstreamCallFailed("x", status=500)})
    with pytest.raises(AssertionError):
        build_coverage(_plan(resolved), nothing)
    done, _ = await run(resolved, {"a": _rows(1)})
    with pytest.raises(AssertionError):
        build_coverage(_plan([_open("a"), _open("b")]), done)


def test_gap_reasons_and_next_actions_match_the_public_vocabulary() -> None:
    """The executor's enums and the envelope's Literal types are the same
    closed sets; the monitoring tuple names every reason."""
    from typing import get_args

    from mcp_zeeker.core.envelope import CoverageNext, CoverageReason

    assert {r.value for r in GapReason} == set(get_args(CoverageReason))
    assert {n.value for n in NextAction} == set(get_args(CoverageNext))
    assert tuple(r.value for r in GapReason) == config.SEARCH_OUTCOMES_FIELDS[7:]


# ---------------------------------------------------------------------------
# Envelope models: closed, and omitted when absent
# ---------------------------------------------------------------------------


def _gap(**overrides) -> dict:
    base = {
        "collection": "guidance",
        "table": "regulatory_guidance",
        "channel": "record",
        "status": "skipped",
        "reason": "index_missing",
        "next": "query_table",
    }
    return {**base, **overrides}


@pytest.mark.parametrize(
    "bad",
    [
        _gap(status="completed"),
        _gap(status="unknown"),
        _gap(reason="guidance_by_topic_fts is missing"),
        _gap(next="run_sql"),
        _gap(channel="fragment"),
        _gap(detail="upstream said no"),
    ],
)
def test_coverage_gap_is_a_closed_model(bad) -> None:
    CoverageGap(**_gap())
    with pytest.raises(ValidationError):
        CoverageGap(**bad)


def test_completed_target_requires_hits_and_forbids_extras() -> None:
    base = {"collection": "guidance", "table": "guidance_by_topic", "channel": "record"}
    assert CoverageCompleted(**base, hits=None).hits is None
    with pytest.raises(ValidationError):
        CoverageCompleted(**base)
    with pytest.raises(ValidationError):
        CoverageCompleted(**base, hits=0, reason="index_missing")


def test_coverage_is_omitted_not_null_when_absent() -> None:
    legacy = Envelope.for_search_results(rows=[], upstream_total_hits={}, failed_tables=0)
    assert "coverage" not in legacy.model_dump(mode="json")["pagination"]
    assert "coverage" not in legacy.model_dump_json()
    assert "coverage" not in Pagination().model_dump()
    assert "coverage" not in Pagination.model_fields, "only the search block declares it"
    coverage = Coverage(
        revision="r",
        collections=["guidance"],
        channels=["record"],
        query_status="complete",
        limited=False,
        targets=[
            CoverageCompleted(
                collection="guidance", table="guidance_by_topic", channel="record", hits=3
            )
        ],
    )
    covered = Envelope.for_search_results(
        rows=[], upstream_total_hits={}, failed_tables=0, coverage=coverage
    )
    assert covered.model_dump(mode="json")["pagination"]["coverage"]["targets"] == [
        {
            "collection": "guidance",
            "table": "guidance_by_topic",
            "channel": "record",
            "status": "completed",
            "hits": 3,
        }
    ]
    with pytest.raises(ValidationError):
        Coverage(
            revision="r",
            collections=[],
            channels=[],
            query_status="unavailable",  # none completed is an error, not a status
            limited=False,
            targets=[],
        )
