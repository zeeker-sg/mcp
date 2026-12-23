"""PERF-1 — whole-search admission (core/upstream_limiter.py SearchAdmission).

Weighted permits, strict arrival order, bounded waits, early refusal, and no
permit left behind on any exit.
"""

from __future__ import annotations

import asyncio
import random

import anyio
import pytest

from mcp_zeeker.core.upstream_limiter import (
    BACKGROUND,
    DIRECT,
    SEARCH,
    SearchAdmission,
    SearchShed,
    UpstreamBusy,
    UpstreamLimiter,
)
from tests.perf.virtual_clock import run_virtual, virtual_now


def _idle(admission: SearchAdmission) -> bool:
    return admission.in_use == 0 and admission.waiting == 0 and not admission._holders


async def _hold(
    admission, weight, seconds, log, name, *, max_wait_s=None, run_within_s=None, early=0
):
    """Hold `weight` permits for `seconds`; give `early` of them back halfway."""
    try:
        async with admission.admit(
            weight, max_wait_s=max_wait_s, run_within_s=run_within_s
        ) as grant:
            log.append((name, "start", virtual_now()))
            await asyncio.sleep(seconds / 2)
            for _ in range(early):
                admission.target_done(grant.token)
            await asyncio.sleep(seconds / 2)
            return grant
    except SearchShed:
        log.append((name, "shed", virtual_now()))
        return None


def test_width_is_the_limiters_search_share() -> None:
    limiter = UpstreamLimiter(total=64, direct_reserved=16, background_max=1)
    assert limiter.search_admission.width == limiter.search_max == 47
    with pytest.raises(ValueError):
        SearchAdmission(0)


def test_admits_at_once_while_permits_are_free() -> None:
    async def main():
        admission = SearchAdmission(10)
        async with admission.admit(4) as first, admission.admit(6) as second:
            assert (first.waited, second.waited) == (False, False)
            assert admission.in_use == 10 and admission.waiting == 0
        assert _idle(admission)
        assert admission.peak_in_use == 10 and admission.admitted == 2

    run_virtual(main)


def test_weight_is_clamped_so_any_search_can_be_admitted() -> None:
    """A plan larger than the width (or an empty one) still gets in: it
    takes the whole width, or one permit."""

    async def main():
        admission = SearchAdmission(5)
        async with admission.admit(99) as grant:
            assert grant.weight == 5 and admission.in_use == 5
        async with admission.admit(0) as grant:
            assert grant.weight == 1
        assert _idle(admission)

    run_virtual(main)


def test_a_search_that_does_not_fit_waits_for_exactly_its_permits() -> None:
    async def main():
        admission = SearchAdmission(10)
        log: list = []
        results = await asyncio.gather(
            _hold(admission, 7, 1.0, log, "a"),
            _hold(admission, 7, 1.0, log, "b"),
        )
        assert log == [("a", "start", 0.0), ("b", "start", 1.0)]
        assert results[1].waited and results[1].wait_ms == 1000.0
        assert _idle(admission)

    run_virtual(main)


def test_strict_arrival_order_small_searches_cannot_overtake_a_waiting_large_one() -> None:
    """No starvation: 3 permits are free while the large search waits, and
    the small searches behind it would fit — they still wait their turn."""

    async def main():
        admission = SearchAdmission(10)
        log: list = []

        async def late_small(i):
            await asyncio.sleep(0.01 * (i + 1))  # arrive after the large one
            await _hold(admission, 2, 1.0, log, f"small{i}")

        await asyncio.gather(
            _hold(admission, 7, 1.0, log, "first"),
            _hold(admission, 9, 1.0, log, "large"),
            *(late_small(i) for i in range(4)),
        )
        order = [name for name, what, _ in log if what == "start"]
        assert order[:2] == ["first", "large"]
        assert dict((n, t) for n, _, t in log)["large"] == 1.0
        assert all(t >= 2.0 for n, _, t in log if n.startswith("small"))
        assert _idle(admission)

    run_virtual(main)


def test_a_permit_comes_back_as_soon_as_its_target_finishes() -> None:
    """A permit is one upstream request in flight. A search with six quick
    targets and one slow one keeps ONE permit for the slow one; the search
    behind starts as soon as the quick ones are done, not 1.5 s later."""

    async def main():
        admission = SearchAdmission(10)
        log: list = []

        async def search(name):
            async with admission.admit(7) as grant:
                log.append((name, "start", virtual_now()))
                await asyncio.sleep(0.05)
                for _ in range(6):
                    admission.target_done(grant.token)
                await asyncio.sleep(1.45)
                admission.target_done(grant.token)
                assert admission._holders[grant.token].held == 0

        first = asyncio.ensure_future(search("a"))
        await asyncio.sleep(0)
        second = asyncio.ensure_future(search("b"))
        await asyncio.sleep(0.06)
        assert admission.in_use == 1 + 7, "a keeps one permit; b is running"
        await asyncio.gather(first, second)
        assert log == [("a", "start", 0.0), ("b", "start", 0.05)]
        assert _idle(admission)

    run_virtual(main)


def test_target_done_never_returns_more_than_was_taken() -> None:
    async def main():
        admission = SearchAdmission(5)
        # Clamped: 8 targets share 5 permits, so the first three to finish
        # free nothing (five targets are still to run on five permits).
        async with admission.admit(8) as grant:
            assert admission.in_use == 5
            for expected in (5, 5, 5, 4, 3, 2, 1, 0):
                admission.target_done(grant.token)
                assert admission.in_use == expected
            admission.target_done(grant.token)  # one too many: ignored
            assert admission.in_use == 0
        assert _idle(admission)
        admission.target_done(grant.token)  # after release: a no-op
        assert _idle(admission)
        # Exit gives back whatever is still held (a cancelled fan-out).
        async with admission.admit(4) as grant:
            admission.target_done(grant.token)
            assert admission.in_use == 3
        assert _idle(admission)

    run_virtual(main)


def test_a_slow_target_does_not_get_quick_searches_refused() -> None:
    """Refusal for starting too late is judged by how long a search's
    QUICKEST target has been taking, so permits held for seconds by slow or
    hung targets do not get a search refused that could still return its
    other targets."""

    async def main():
        admission = SearchAdmission(4)
        log: list = []

        async def search(name):
            try:
                async with admission.admit(2, max_wait_s=2.75, run_within_s=3.0) as grant:
                    log.append((name, "start", virtual_now()))
                    await asyncio.sleep(0.05)
                    admission.target_done(grant.token)  # the quick target
                    await asyncio.sleep(1.95)  # the slow one, cut at 2.0 s
            except SearchShed:
                log.append((name, "shed", virtual_now()))

        await asyncio.gather(*(search(f"s{i}") for i in range(6)))
        # Three searches get in by 0.05 s; then every permit is held by a
        # slow target until 2.0 s. The last three start from 2.0 s with about
        # 1 s left — plenty for a 0.05 s target — and are not refused.
        assert [what for _, what, _ in log].count("shed") == 0
        starts = sorted(t for _, what, t in log if what == "start")
        assert starts[:3] == [0.0, 0.0, 0.05]
        assert starts[3] == 2.0 and starts[5] < 2.2
        assert _idle(admission)

    run_virtual(main)


def test_wait_is_bounded_and_refusal_is_explicit() -> None:
    async def main():
        admission = SearchAdmission(4)
        log: list = []
        await asyncio.gather(
            _hold(admission, 4, 10.0, log, "holder"),
            _hold(admission, 4, 1.0, log, "waiter", max_wait_s=2.0),
        )
        assert ("waiter", "shed", 2.0) in log, "refused when its wait ran out, not later"
        assert admission.shed == 1 and _idle(admission)

    run_virtual(main)


def test_no_wait_budget_at_all_is_refused_at_once() -> None:
    async def main():
        admission = SearchAdmission(4)
        async with admission.admit(4):
            with pytest.raises(SearchShed):
                async with admission.admit(1, max_wait_s=0.0):
                    pass
            assert admission.waiting == 0
        assert _idle(admission)

    run_virtual(main)


def test_hopeless_waiters_are_refused_early_not_after_their_whole_wait() -> None:
    """20 searches of the full width, 1 s each, 3.5 s of patience: only the
    first four can ever start. The other sixteen learn that as soon as the
    first search finishes (the first evidence of the pace), not at 3.5 s."""

    async def main():
        admission = SearchAdmission(4)
        log: list = []
        await asyncio.gather(
            *(_hold(admission, 4, 1.0, log, f"s{i}", max_wait_s=3.5) for i in range(20))
        )
        started = [t for _, what, t in log if what == "start"]
        shed = [t for _, what, t in log if what == "shed"]
        assert started == [0.0, 1.0, 2.0, 3.0]
        assert len(shed) == 16 and set(shed) == {1.0}
        assert _idle(admission)

    run_virtual(main)


def test_a_waiter_that_could_start_but_not_finish_in_its_budget_is_refused_early() -> None:
    """Admitting a search with less time left than searches are taking
    would spend upstream capacity on an answer that cannot arrive. With 1 s
    searches and a 3.5 s budget, the fourth would start at 3.0 s and end at
    4.0 s: it is refused at 1.0 s instead, and only three run."""

    async def main():
        admission = SearchAdmission(4)
        log: list = []
        await asyncio.gather(
            *(
                _hold(admission, 4, 1.0, log, f"s{i}", max_wait_s=3.4, run_within_s=3.5)
                for i in range(6)
            )
        )
        assert [t for _, what, t in log if what == "start"] == [0.0, 1.0, 2.0]
        assert [t for _, what, t in log if what == "shed"] == [1.0, 1.0, 1.0]
        assert _idle(admission)

    run_virtual(main)


def test_an_arrival_into_a_hopeless_queue_is_refused_on_arrival() -> None:
    async def main():
        admission = SearchAdmission(4)
        log: list = []

        async def late():
            await asyncio.sleep(1.5)  # the pace (1 s per search) is known by now
            await _hold(admission, 4, 1.0, log, "late", max_wait_s=0.2)

        await asyncio.gather(
            *(_hold(admission, 4, 1.0, log, f"s{i}") for i in range(4)),
            late(),
        )
        assert ("late", "shed", 1.5) in log
        assert _idle(admission)

    run_virtual(main)


def test_nothing_is_refused_on_a_guess() -> None:
    """Before any search of this busy period has finished there is no pace
    to project from: a waiter waits rather than being refused."""

    async def main():
        admission = SearchAdmission(4)
        log: list = []
        await asyncio.gather(
            _hold(admission, 4, 1.0, log, "a"),
            _hold(admission, 4, 1.0, log, "b", max_wait_s=1.5),
        )
        assert ("b", "start", 1.0) in log

    run_virtual(main)


def test_the_pace_of_a_past_busy_period_is_forgotten_once_idle() -> None:
    async def main():
        admission = SearchAdmission(4)
        log: list = []
        await asyncio.gather(*(_hold(admission, 4, 5.0, log, f"slow{i}") for i in range(2)))
        assert _idle(admission) and admission.quick_s is None
        # A new burst of fast searches must not be judged by the 5 s holds.
        log.clear()
        await asyncio.gather(
            *(_hold(admission, 4, 0.1, log, f"fast{i}", max_wait_s=1.0) for i in range(5))
        )
        assert [what for _, what, _ in log].count("shed") == 0

    run_virtual(main)


def _head_blocks_or_queue_empty(admission: SearchAdmission) -> bool:
    """The settled-state invariant: between calls, either nobody waits or
    the head waiter does not fit (otherwise a free permit sits idle)."""
    return (
        not admission._waiters or admission.in_use + admission._waiters[0].weight > admission.width
    )


def test_freed_permits_go_to_the_next_search_when_a_permit_return_sheds_the_head() -> None:
    """Review comment 9, permit-return path. Width 3, all three held; a
    three-permit search is queued ahead of a one-permit search. One permit
    comes back at 0.1 s (the first evidence of the pace, 0.1 s): the head
    still does not fit, and is refused because it cannot finish in its
    0.15 s budget. The one-permit search now fits and must start AT ONCE —
    the other two permits stay held until 10 s, long past its own 1 s wait."""

    async def main():
        admission = SearchAdmission(3)
        log: list = []

        async def holder():
            async with admission.admit(3) as grant:
                await asyncio.sleep(0.1)
                admission.target_done(grant.token)
                await asyncio.sleep(9.9)

        async def big():
            await asyncio.sleep(0.01)
            await _hold(admission, 3, 1.0, log, "big", max_wait_s=0.14, run_within_s=0.15)

        async def small():
            await asyncio.sleep(0.02)
            await _hold(admission, 1, 0.5, log, "small", max_wait_s=1.0, run_within_s=1.5)

        async def watch():
            await asyncio.sleep(0.1)
            await asyncio.sleep(0)
            assert _head_blocks_or_queue_empty(admission), "a permit sits idle"

        await asyncio.gather(holder(), big(), small(), watch())
        assert ("big", "shed", pytest.approx(0.1)) in log
        assert ("small", "start", pytest.approx(0.1)) in log, log
        assert _idle(admission)

    run_virtual(main)


def test_freed_permits_go_to_the_next_search_when_an_arrival_sheds_the_head() -> None:
    """Review comment 9, arrival path. Two of three permits are held until
    10 s; one is free. A three-permit search waits at the head with a 0.2 s
    budget. When a one-permit search arrives at 0.25 s the head can no
    longer finish in time and is refused — and the newcomer, which fits,
    must be admitted on arrival, not left to wait out its 1 s."""

    async def main():
        admission = SearchAdmission(3)
        log: list = []

        async def quick():  # sets the pace: 0.1 s to a first answer
            async with admission.admit(1):
                await asyncio.sleep(0.1)

        async def long_holder():
            async with admission.admit(2):
                await asyncio.sleep(10.0)

        async def big():
            await asyncio.sleep(0.12)
            await _hold(admission, 3, 1.0, log, "big", max_wait_s=1.0, run_within_s=0.2)

        async def small():
            await asyncio.sleep(0.25)
            return await _hold(admission, 1, 0.5, log, "small", max_wait_s=1.0, run_within_s=1.5)

        results = await asyncio.gather(quick(), long_holder(), big(), small())
        assert ("big", "shed", pytest.approx(0.25)) in log
        assert ("small", "start", pytest.approx(0.25)) in log, log
        assert results[3].waited is False and results[3].wait_ms == 0.0, "it never waited"
        assert _idle(admission)

    run_virtual(main)


def test_a_head_that_can_still_be_served_is_not_overtaken() -> None:
    """The fairness rule the grant pass keeps: strict arrival order. Same
    queue as above, but the three-permit head has budget to spare, so it is
    NOT refused: the one-permit search behind it waits although a permit is
    free, and starts only after the head has started (no starvation of wide
    searches by a stream of narrow ones)."""

    async def main():
        admission = SearchAdmission(3)
        log: list = []

        async def holder():
            async with admission.admit(3) as grant:
                await asyncio.sleep(0.1)
                admission.target_done(grant.token)
                await asyncio.sleep(0.9)

        async def big():
            await asyncio.sleep(0.01)
            await _hold(admission, 3, 1.0, log, "big", max_wait_s=5.0, run_within_s=6.0)

        async def small():
            await asyncio.sleep(0.02)
            await _hold(admission, 1, 0.5, log, "small", max_wait_s=5.0, run_within_s=6.0)

        await asyncio.gather(holder(), big(), small())
        starts = {name: t for name, what, t in log if what == "start"}
        assert set(starts) == {"big", "small"}, log
        assert starts["big"] == pytest.approx(1.0)
        assert starts["small"] >= starts["big"]
        assert _idle(admission)

    run_virtual(main)


def test_cancelled_while_waiting_holds_nothing_and_unblocks_the_queue() -> None:
    async def main():
        admission = SearchAdmission(10)
        log: list = []
        holder = asyncio.ensure_future(_hold(admission, 7, 5.0, log, "holder"))
        await asyncio.sleep(0)
        large = asyncio.ensure_future(_hold(admission, 9, 1.0, log, "large"))
        await asyncio.sleep(0)
        small = asyncio.ensure_future(_hold(admission, 3, 1.0, log, "small"))
        await asyncio.sleep(0.1)
        assert admission.waiting == 2, "small is behind large, though it would fit"
        large.cancel()
        with pytest.raises(asyncio.CancelledError):
            await large
        await asyncio.sleep(0)
        assert admission.waiting == 0 and admission.in_use == 10, "small moved up and started"
        await asyncio.gather(holder, small)
        assert _idle(admission)

    run_virtual(main)


def test_freed_permits_go_to_the_next_search_when_a_cancellation_leaves_a_hopeless_head() -> None:
    """Review comment 9, third path (verifier V2): a waiter leaving by
    cancellation. Width 4, three permits held by a hung target; the pace is
    0.9 s. Queue: w1 (2), big (3, budget 10 s), small (1). At 10.2 s w1 is
    cancelled: big is now the head, does not fit, and can no longer finish
    inside its budget (10.2 + 0.9 >= 11). It must be refused there and then, so
    small starts at once in the idle permit, not when big's own wait runs out
    at 10.75 s. (max_wait = budget - 0.25 s, as tools/search.py passes them.)"""

    async def main():
        admission = SearchAdmission(4)
        log: list = []
        hung = asyncio.ensure_future(_hold(admission, 3, 100.0, log, "hung"))
        pace = asyncio.ensure_future(_hold(admission, 1, 1.8, log, "pace", early=1))
        await asyncio.sleep(1.0)
        assert admission.quick_s == pytest.approx(0.9) and admission.in_use == 3
        w1 = asyncio.ensure_future(
            _hold(admission, 2, 1.0, log, "w1", max_wait_s=99.75, run_within_s=100.0)
        )
        await asyncio.sleep(0)
        big = asyncio.ensure_future(
            _hold(admission, 3, 1.0, log, "big", max_wait_s=9.75, run_within_s=10.0)
        )
        await asyncio.sleep(0)
        small = asyncio.ensure_future(
            _hold(admission, 1, 1.0, log, "small", max_wait_s=19.75, run_within_s=20.0)
        )
        await asyncio.sleep(9.2)
        assert admission.waiting == 3
        w1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await w1
        await asyncio.sleep(0)
        assert ("big", "shed", pytest.approx(10.2)) in log, log
        assert ("small", "start", pytest.approx(10.2)) in log, log
        assert _head_blocks_or_queue_empty(admission)
        hung.cancel()
        await asyncio.gather(hung, pace, big, small, return_exceptions=True)
        assert _idle(admission)

    run_virtual(main)


def test_cancelled_in_the_same_instant_it_is_granted_gives_the_permits_back() -> None:
    async def main():
        admission = SearchAdmission(4)
        log: list = []
        holding = admission.admit(4)
        await holding.__aenter__()
        waiter = asyncio.ensure_future(_hold(admission, 4, 1.0, log, "waiter"))
        behind = asyncio.ensure_future(_hold(admission, 4, 1.0, log, "behind"))
        await asyncio.sleep(0.5)
        assert admission.waiting == 2
        await holding.__aexit__(None, None, None)  # grants `waiter` ...
        assert admission.waiting == 1 and admission.in_use == 4
        waiter.cancel()  # ... which is cancelled before it has run again
        with pytest.raises(asyncio.CancelledError):
            await waiter
        await behind
        assert ("behind", "start", 0.5) in log
        assert not any(name == "waiter" for name, _, _ in log)
        assert _idle(admission)

    run_virtual(main)


@pytest.mark.parametrize("seed", range(8))
def test_random_cancellations_and_timeouts_never_leak_a_permit(seed) -> None:
    async def main():
        rng = random.Random(seed)
        admission = SearchAdmission(12)
        tasks = []
        for _ in range(120):
            await asyncio.sleep(rng.random() * 0.02)
            task = asyncio.ensure_future(
                _hold(
                    admission,
                    rng.randint(1, 14),
                    rng.random() * 0.2,
                    [],
                    "x",
                    max_wait_s=rng.choice([None, 0.0, 0.05, 0.5]),
                    run_within_s=rng.choice([None, 0.3, 1.0]),
                    early=rng.randint(0, 16),
                )
            )
            tasks.append(task)
            if rng.random() < 0.4:
                asyncio.get_running_loop().call_later(rng.random() * 0.2, task.cancel)
            assert admission.in_use <= admission.width
            assert admission.in_use == sum(h.held for h in admission._holders.values())
            assert _head_blocks_or_queue_empty(admission), "a free permit sits idle"
        # Bounded: a leaked permit leaves a waiter blocked forever; fail
        # instead of stalling CI (virtual seconds — the scenario needs < 10).
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=600)
        assert _idle(admission)
        assert admission.peak_in_use <= admission.width

    run_virtual(main)


# ---------------------------------------------------------------------------
# Lock order and the other work classes
# ---------------------------------------------------------------------------


def test_admission_then_slots_a_search_holds_no_slot_while_it_waits() -> None:
    """Admission is taken BEFORE any slot, never the reverse: while a search
    waits for admission the limiter shows nothing held or queued for it, and
    once admitted its slots are all free at once."""

    async def main():
        limiter = UpstreamLimiter(total=10, direct_reserved=2, background_max=1)
        admission = limiter.search_admission  # width 7
        waited_for_slot = []

        async def search(weight):
            async with admission.admit(weight):

                async def target():
                    async with limiter.slot(SEARCH) as slot:
                        waited_for_slot.append(slot.waited)
                        await asyncio.sleep(1.0)

                async with anyio.create_task_group() as tg:
                    for _ in range(weight):
                        tg.start_soon(target)

        first = asyncio.ensure_future(search(5))
        await asyncio.sleep(0.1)
        second = asyncio.ensure_future(search(5))
        await asyncio.sleep(0.1)
        assert admission.waiting == 1
        assert limiter.in_flight(SEARCH) == 5 and limiter.queued(SEARCH) == 0
        await asyncio.gather(first, second)
        assert waited_for_slot == [False] * 10, "an admitted search never queues for a slot"
        assert limiter.in_flight_total == 0 and limiter.queued_total == 0
        assert _idle(admission)

    run_virtual(main)


def test_direct_lookups_do_not_take_admission_and_keep_their_reserve() -> None:
    async def main():
        limiter = UpstreamLimiter(total=10, direct_reserved=2, background_max=1)
        admission = limiter.search_admission
        async with admission.admit(admission.width):
            async with anyio.create_task_group() as tg:

                async def target():
                    async with limiter.slot(SEARCH):
                        await asyncio.sleep(1.0)

                for _ in range(admission.width):
                    tg.start_soon(target)
                await asyncio.sleep(0.1)
                # The search share is full and a second search is queued ...
                queued = asyncio.ensure_future(_hold(admission, 1, 0.1, [], "q"))
                await asyncio.sleep(0.1)
                assert admission.waiting == 1
                # ... and a direct lookup still gets a slot without waiting.
                async with limiter.slot(DIRECT) as slot:
                    assert slot.waited is False
        await queued
        assert limiter.in_flight_total == 0

    run_virtual(main)


def test_background_work_yields_while_a_search_waits_for_admission() -> None:
    """The warmer must yield to a search queued for admission even though
    the search share is not full and nothing is queued for a slot."""

    async def main():
        limiter = UpstreamLimiter(total=10, direct_reserved=2, background_max=1)
        admission = limiter.search_admission  # width 7
        async with admission.admit(5):
            assert not limiter.under_user_load()
            async with limiter.slot(BACKGROUND):
                pass  # allowed: nobody is waiting
            waiter = asyncio.ensure_future(_hold(admission, 5, 0.1, [], "w"))
            await asyncio.sleep(0.1)
            assert admission.waiting == 1
            assert limiter.in_flight(SEARCH) < limiter.search_max
            assert limiter.queued_total == 0
            assert limiter.under_user_load()
            with pytest.raises(UpstreamBusy):
                async with limiter.slot(BACKGROUND):
                    pass
        await waiter
        assert not limiter.under_user_load()

    run_virtual(main)
