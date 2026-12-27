"""PERF-1 — the request deadline primitive (core/deadline.py)."""

from __future__ import annotations

import asyncio

import anyio
import httpx
import pytest
from structlog.testing import capture_logs

from mcp_zeeker import config
from mcp_zeeker.core import deadline
from mcp_zeeker.core.datasette_client import DatasetteClient, UpstreamCallFailed
from tests.perf.virtual_clock import run_virtual, virtual_now


def test_no_deadline_bound_means_configured_budgets() -> None:
    async def main():
        assert deadline.current() is None
        assert deadline.remaining() is None
        assert deadline.clamp(2.0) == 2.0
        assert deadline.clamp(2.0, reserve=0.5) == 2.0, "no deadline, nothing to reserve from"

    run_virtual(main)


def test_sub_budget_is_the_smaller_of_configured_and_remaining() -> None:
    async def main():
        with deadline.budget(3.0):
            assert deadline.remaining() == pytest.approx(3.0)
            assert deadline.clamp(2.0) == pytest.approx(2.0)
            await asyncio.sleep(1.5)
            assert deadline.clamp(2.0) == pytest.approx(1.5)
            assert deadline.clamp(2.0, reserve=0.5) == pytest.approx(1.0)
            await asyncio.sleep(1.4)
            assert deadline.clamp(2.0, reserve=0.5) == 0.0, "never negative"
        assert deadline.current() is None

    run_virtual(main)


def test_an_inner_budget_can_never_outlive_the_outer_one() -> None:
    async def main():
        started = virtual_now()
        with deadline.budget(1.0) as outer:
            with deadline.budget(60.0) as inner:
                assert deadline.remaining() == pytest.approx(1.0)
                await asyncio.sleep(30)
            assert inner.cancelled_caught, "the inner budget was cut to the outer one"
            await asyncio.sleep(0)  # the outer deadline has passed too
        assert outer.cancelled_caught
        assert virtual_now() - started == pytest.approx(1.0)

    run_virtual(main)


def test_child_tasks_see_the_deadline() -> None:
    async def main():
        seen = []

        async def child():
            seen.append(deadline.remaining())

        with deadline.budget(2.0):
            async with anyio.create_task_group() as tg:
                tg.start_soon(child)
        assert seen == [pytest.approx(2.0)]

    run_virtual(main)


def test_expiry_is_caught_by_the_budget_that_ran_out() -> None:
    async def main():
        with deadline.budget(0.5) as scope:
            await asyncio.sleep(10)
        assert scope.cancelled_caught

    run_virtual(main)


def test_a_cancellation_from_outside_is_never_caught() -> None:
    """Client disconnect / shutdown: the budget must let it through."""

    async def main():
        entered = asyncio.Event()
        scopes = []

        async def call():
            with deadline.budget(10.0) as scope:
                scopes.append(scope)
                entered.set()
                await asyncio.sleep(60)

        task = asyncio.ensure_future(call())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not scopes[0].cancelled_caught

    run_virtual(main)


# ---------------------------------------------------------------------------
# Retry back-off never sleeps into the deadline
# ---------------------------------------------------------------------------


def _flaky_client(statuses: list[int], seen: list[float]) -> DatasetteClient:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(virtual_now())
        status = statuses.pop(0)
        return httpx.Response(status, json={"database": "pdpc", "tables": []})

    return DatasetteClient(
        httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://upstream")
    )


def test_retry_runs_when_the_deadline_leaves_room() -> None:
    async def main():
        seen: list[float] = []
        client = _flaky_client([503, 200], seen)
        with deadline.budget(5.0):
            await client.get_database("pdpc")
        assert len(seen) == 2
        assert 0.25 <= seen[1] - seen[0] <= 0.5, "the usual jittered back-off"

    run_virtual(main)


@pytest.mark.parametrize("status", [502, 503])
def test_no_retry_when_the_time_left_cannot_cover_backoff_and_attempt(status) -> None:
    async def main():
        seen: list[float] = []
        client = _flaky_client([status, 200], seen)
        started = virtual_now()
        with deadline.budget(0.3) as scope:  # < 0.25 back-off + 0.1 attempt
            with pytest.raises(UpstreamCallFailed) as err:
                await client.get_database("pdpc")
        assert err.value.status == status
        assert len(seen) == 1, "no second attempt"
        assert virtual_now() == started, "failed at once: no sleep at all"
        assert not scope.cancelled_caught

    run_virtual(main)


def test_retry_is_unchanged_without_a_deadline() -> None:
    async def main():
        seen: list[float] = []
        client = _flaky_client([503, 200], seen)
        await client.get_database("pdpc")
        assert len(seen) == 2

    run_virtual(main)


# ---------------------------------------------------------------------------
# The aggregate event
# ---------------------------------------------------------------------------


def test_request_budget_fields_are_locked() -> None:
    assert config.REQUEST_BUDGET_FIELDS == (
        "request_id",
        "ip_prefix",
        "tool",
        "outcome",
        "budget_ms",
        "elapsed_ms",
        "admission_wait_ms",
        "admission_weight",
        "admission_in_use",
        "admission_waiting",
    )
    # A separate event: the locked tool_call line gained no field.
    assert not set(config.REQUEST_BUDGET_FIELDS) & set(config.LOG_FIELDS) - {
        "request_id",
        "ip_prefix",
        "tool",
    }


def test_request_budget_event_reports_the_request_deadline_not_an_inner_budget() -> None:
    async def main():
        with capture_logs() as logs:
            with deadline.budget(4.0):
                await asyncio.sleep(1.0)
                with deadline.budget(0.5):
                    deadline.emit_request_budget(
                        "search", "shed", admission_wait_ms=7, admission_weight=3
                    )
        (event,) = [e for e in logs if e["event"] == "request_budget"]
        payload = {k: v for k, v in event.items() if k not in ("event", "log_level")}
        assert set(payload) == set(config.REQUEST_BUDGET_FIELDS) - {"request_id", "ip_prefix"}
        assert payload["budget_ms"] == 4000 and payload["elapsed_ms"] == 1000
        assert all(isinstance(v, int) for k, v in payload.items() if k not in ("tool", "outcome"))

    run_virtual(main)
