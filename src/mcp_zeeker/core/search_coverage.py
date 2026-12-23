"""
Search coverage — the public report of which planned targets ran (SRCH-2).

Pure: turns a frozen plan plus the executor's per-target outcomes
(`core.search.SearchRun`) into the typed `pagination.coverage` block and the
aggregate monitoring counts. No upstream call, no logging.

Safety: every string in a coverage block is either a declared public
identifier (collection ID, public table name, channel) or a member of a
closed vocabulary (status, reason, next). Internal causes are mapped to that
vocabulary in `core.search`; an index name, a fragment table name or upstream
error text cannot reach this module's output because no field carries one.
"""

from __future__ import annotations

from mcp_zeeker import config
from mcp_zeeker.core.envelope import Coverage, CoverageCompleted, CoverageGap
from mcp_zeeker.core.search import GapReason, SearchRun, TargetOutcome, TargetStatus
from mcp_zeeker.core.search_plan import SearchPlan


def _entry(outcome: TargetOutcome) -> CoverageCompleted | CoverageGap:
    target = outcome.target
    if outcome.completed:
        return CoverageCompleted(
            collection=target.collection,
            table=target.table,
            channel=target.channel.value,
            hits=outcome.hits,
        )
    # A gap always carries a reason and a next action (execute_plan sets both).
    assert outcome.reason is not None and outcome.next is not None
    return CoverageGap(
        collection=target.collection,
        table=target.table,
        channel=target.channel.value,
        status=outcome.status.value,
        reason=outcome.reason.value,
        next=outcome.next.value,
    )


def build_coverage(plan: SearchPlan, run: SearchRun) -> Coverage:
    """The coverage block for a search in which at least one target completed.

    One entry per planned target, in plan order. `query_status` follows the
    SRCH-2 table: `complete` when every target completed, otherwise `partial`
    (when none completed the handler raises instead of building a response).
    """
    assert [o.target for o in run.outcomes] == list(plan.targets), (
        "coverage needs exactly one outcome per planned target, in plan order"
    )
    assert run.completed, "no coverage block without a completed target"
    return Coverage(
        revision=plan.revision,
        collections=list(plan.collections),
        channels=[channel.value for channel in plan.channels],
        query_status="partial" if run.gaps else "complete",
        limited=run.limited,
        targets=[_entry(outcome) for outcome in run.outcomes],
    )


def outcome_counts(run: SearchRun) -> dict[str, int]:
    """Aggregate counts for the `search_outcomes` monitoring event — the
    non-context fields of config.SEARCH_OUTCOMES_FIELDS. Counts only."""
    counts = {
        "planned": len(run.outcomes),
        "completed": sum(1 for o in run.outcomes if o.status is TargetStatus.COMPLETED),
        "skipped": sum(1 for o in run.outcomes if o.status is TargetStatus.SKIPPED),
        "failed": sum(1 for o in run.outcomes if o.status is TargetStatus.FAILED),
    }
    for reason in GapReason:
        counts[reason.value] = sum(1 for o in run.outcomes if o.reason is reason)
    assert tuple(counts) == config.SEARCH_OUTCOMES_FIELDS[3:]
    return counts
