"""
PERF-1 (acceptance-matrix row 12) — process-wide upstream limiter, unit level.

The limiter (`core/upstream_limiter.py`) is exercised directly here with
event-gated holders, so every assertion is about limiter STATE (in-flight,
queued, granted) rather than elapsed time:

  1. Direct capacity is reserved: with the search share exhausted and more
     searches queued, a direct acquisition is granted without waiting.
  2. Search never exceeds its share; direct never exceeds the total.
  3. Background is non-blocking, bounded by its own share, and refused while
     user traffic is queued or the search share is exhausted.
  4. Cancellation safety: cancelled waiters, cancelled holders and a whole
     cancelled task group all leave the limiter at full capacity.
  5. Work classes are conveyed by a contextvar; unknown callers default to
     the shared (search) class so they can never consume the direct reserve.
"""

from __future__ import annotations

import anyio
import pytest

from mcp_zeeker.core.upstream_limiter import (
    BACKGROUND,
    DIRECT,
    SEARCH,
    UpstreamBusy,
    UpstreamLimiter,
    current_work_class,
    upstream_work_class,
)


def _limiter() -> UpstreamLimiter:
    # total 6 = 2 reserved for direct + 1 background + 3 search.
    return UpstreamLimiter(total=6, direct_reserved=2, background_max=1)


async def _hold(limiter: UpstreamLimiter, cls: str, entered: list, gate: anyio.Event) -> None:
    async with limiter.slot(cls):
        entered.append(cls)
        await gate.wait()


async def _settle() -> None:
    # Let started tasks run up to their first blocking point.
    for _ in range(5):
        await anyio.lowlevel.checkpoint()


def test_share_arithmetic() -> None:
    lim = _limiter()
    assert lim.total == 6
    assert lim.direct_reserved == 2
    assert lim.background_max == 1
    assert lim.search_max == 3  # total - reserved - background


@pytest.mark.parametrize(
    ("total", "reserved", "background"),
    [(0, 0, 1), (4, 4, 1), (4, 3, 1), (4, 1, 0), (4, 1, 3)],
)
def test_invalid_shares_rejected(total: int, reserved: int, background: int) -> None:
    with pytest.raises(ValueError):
        UpstreamLimiter(total=total, direct_reserved=reserved, background_max=background)


async def test_search_capped_at_share_and_direct_uses_reserve() -> None:
    lim = _limiter()
    gate = anyio.Event()
    entered: list[str] = []
    async with anyio.create_task_group() as tg:
        for _ in range(10):
            tg.start_soon(_hold, lim, SEARCH, entered, gate)
        await _settle()
        # Search is capped at its share; the rest queue.
        assert entered.count(SEARCH) == 3
        assert lim.in_flight(SEARCH) == 3
        assert lim.queued(SEARCH) == 7
        # Direct lookups get the reserved slots immediately (no queueing)
        # and may also use the idle background slot — up to the total.
        for _ in range(3):
            tg.start_soon(_hold, lim, DIRECT, entered, gate)
        await _settle()
        assert entered.count(DIRECT) == 3
        assert lim.queued(DIRECT) == 0
        assert lim.in_flight_total == 6
        assert lim.peak_in_flight == 6
        # A 4th direct exceeds the total and must wait.
        tg.start_soon(_hold, lim, DIRECT, entered, gate)
        await _settle()
        assert entered.count(DIRECT) == 3
        assert lim.queued(DIRECT) == 1
        gate.set()
    assert lim.in_flight_total == 0
    assert lim.peak_in_flight == 6
    assert entered.count(SEARCH) == 10 and entered.count(DIRECT) == 4


async def test_direct_not_starved_by_search_backlog() -> None:
    """While searches saturate their share AND queue, a direct acquisition is
    granted on the spot — its wait does not depend on the search backlog."""
    lim = _limiter()
    gate = anyio.Event()
    entered: list[str] = []
    async with anyio.create_task_group() as tg:
        for _ in range(200):
            tg.start_soon(_hold, lim, SEARCH, entered, gate)
        await _settle()
        assert lim.queued(SEARCH) == 197
        async with lim.slot(DIRECT) as admission:
            assert admission.waited is False
            assert lim.in_flight(DIRECT) == 1
        gate.set()
    assert lim.in_flight_total == 0


async def test_background_is_nonblocking_and_bounded() -> None:
    lim = _limiter()
    gate = anyio.Event()
    entered: list[str] = []
    async with anyio.create_task_group() as tg:
        tg.start_soon(_hold, lim, BACKGROUND, entered, gate)
        await _settle()
        assert lim.in_flight(BACKGROUND) == 1
        # Second background exceeds its share → refused immediately.
        with pytest.raises(UpstreamBusy):
            async with lim.slot(BACKGROUND):
                pass  # pragma: no cover
        assert lim.background_refusals == 1
        # Search share is untouched by background work.
        for _ in range(3):
            tg.start_soon(_hold, lim, SEARCH, entered, gate)
        await _settle()
        assert lim.in_flight(SEARCH) == 3
        gate.set()
    assert lim.in_flight_total == 0


async def test_background_refused_under_user_load() -> None:
    """Background yields: refused while user traffic is queued, even though
    its own share is free."""
    lim = _limiter()
    gate = anyio.Event()
    entered: list[str] = []
    assert lim.under_user_load() is False
    async with anyio.create_task_group() as tg:
        for _ in range(4):  # 3 in flight + 1 queued
            tg.start_soon(_hold, lim, SEARCH, entered, gate)
        await _settle()
        assert lim.under_user_load() is True
        with pytest.raises(UpstreamBusy):
            async with lim.slot(BACKGROUND):
                pass  # pragma: no cover
        assert lim.in_flight(BACKGROUND) == 0
        gate.set()
    assert lim.under_user_load() is False
    async with lim.slot(BACKGROUND):
        assert lim.in_flight(BACKGROUND) == 1


async def test_background_never_takes_direct_reserve() -> None:
    lim = _limiter()
    gate = anyio.Event()
    entered: list[str] = []
    async with anyio.create_task_group() as tg:
        for _ in range(6):  # direct fills the whole total
            tg.start_soon(_hold, lim, DIRECT, entered, gate)
        await _settle()
        with pytest.raises(UpstreamBusy):
            async with lim.slot(BACKGROUND):
                pass  # pragma: no cover
        gate.set()
    assert lim.in_flight_total == 0


async def _assert_full_capacity(lim: UpstreamLimiter) -> None:
    """Every share can be filled again exactly to its cap."""
    assert lim.in_flight_total == 0
    assert lim.queued_total == 0
    gate = anyio.Event()
    entered: list[str] = []
    async with anyio.create_task_group() as tg:
        # Background first: it is refused once the search share is full.
        tg.start_soon(_hold, lim, BACKGROUND, entered, gate)
        await _settle()
        for _ in range(lim.search_max):
            tg.start_soon(_hold, lim, SEARCH, entered, gate)
        await _settle()
        for _ in range(lim.direct_reserved):
            tg.start_soon(_hold, lim, DIRECT, entered, gate)
        await _settle()
        assert lim.in_flight_total == lim.total
        assert lim.queued_total == 0
        gate.set()
    assert lim.in_flight_total == 0


async def test_cancelled_waiters_release_nothing_and_leave_full_capacity() -> None:
    lim = _limiter()
    gate = anyio.Event()
    entered: list[str] = []
    async with anyio.create_task_group() as holders:
        for _ in range(3):
            holders.start_soon(_hold, lim, SEARCH, entered, gate)
        await _settle()
        async with anyio.create_task_group() as waiters:
            for _ in range(25):
                waiters.start_soon(_hold, lim, SEARCH, entered, gate)
                waiters.start_soon(_hold, lim, DIRECT, entered, gate)
            await _settle()
            assert lim.queued_total > 0
            waiters.cancel_scope.cancel()
        assert lim.queued_total == 0
        gate.set()
    await _assert_full_capacity(lim)


async def test_cancelled_holders_release() -> None:
    lim = _limiter()
    never = anyio.Event()
    entered: list[str] = []
    async with anyio.create_task_group() as tg:
        tg.start_soon(_hold, lim, BACKGROUND, entered, never)
        await _settle()
        for _ in range(3):
            tg.start_soon(_hold, lim, SEARCH, entered, never)
        for _ in range(2):
            tg.start_soon(_hold, lim, DIRECT, entered, never)
        await _settle()
        assert lim.in_flight_total == 6
        tg.cancel_scope.cancel()
    await _assert_full_capacity(lim)


async def test_whole_task_group_cancelled_by_deadline() -> None:
    """move_on_after expiry (the fan-out budget shape) cancels holders AND
    waiters together; the limiter returns to full capacity."""
    lim = _limiter()
    never = anyio.Event()
    entered: list[str] = []
    with anyio.move_on_after(0.05) as scope:
        async with anyio.create_task_group() as tg:
            for _ in range(40):
                tg.start_soon(_hold, lim, SEARCH, entered, never)
            for _ in range(10):
                tg.start_soon(_hold, lim, DIRECT, entered, never)
    assert scope.cancelled_caught
    await _assert_full_capacity(lim)


async def test_waiter_granted_then_cancelled_releases() -> None:
    """A waiter handed a slot by a release but cancelled before it resumes
    must not leak that slot (the hand-off race)."""
    lim = UpstreamLimiter(total=3, direct_reserved=1, background_max=1)  # search_max 1
    gate = anyio.Event()
    entered: list[str] = []
    async with anyio.create_task_group() as tg:
        tg.start_soon(_hold, lim, SEARCH, entered, gate)
        await _settle()
        async with anyio.create_task_group() as waiters:
            waiters.start_soon(_hold, lim, SEARCH, entered, anyio.Event())
            await _settle()
            # Release the holder and cancel the waiter in the same tick.
            gate.set()
            waiters.cancel_scope.cancel()
    await _assert_full_capacity(lim)


async def test_wait_reports_waited_and_wait_ms() -> None:
    lim = UpstreamLimiter(total=3, direct_reserved=1, background_max=1)
    gate = anyio.Event()
    entered: list[str] = []
    results = []

    async def _second() -> None:
        async with lim.slot(SEARCH) as admission:
            results.append(admission)

    async with anyio.create_task_group() as tg:
        tg.start_soon(_hold, lim, SEARCH, entered, gate)
        await _settle()
        tg.start_soon(_second)
        await _settle()
        assert lim.queued(SEARCH) == 1
        gate.set()
    assert results[0].waited is True
    assert results[0].wait_ms >= 0.0
    async with lim.slot(SEARCH) as admission:
        assert admission.waited is False


def test_default_work_class_is_shared_search() -> None:
    assert current_work_class() == SEARCH


def test_work_class_contextvar_scoping() -> None:
    with upstream_work_class(DIRECT):
        assert current_work_class() == DIRECT
        with upstream_work_class(BACKGROUND):
            assert current_work_class() == BACKGROUND
        assert current_work_class() == DIRECT
    assert current_work_class() == SEARCH


def test_unknown_work_class_rejected() -> None:
    with pytest.raises(ValueError):
        with upstream_work_class("priority"):
            pass  # pragma: no cover


async def test_snapshot_has_no_request_data() -> None:
    lim = _limiter()
    snap = lim.snapshot()
    assert set(snap) == {"in_flight", "queued"}
    assert all(isinstance(v, int) for v in snap.values())
