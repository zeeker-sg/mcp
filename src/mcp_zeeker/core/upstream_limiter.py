"""
Process-wide upstream limiter — PERF-1 (acceptance-matrix row 12).

Every upstream HTTP request this process makes goes through ONE limiter, owned
by the lifespan-built httpx client (`core/http_client.py`, `LimitedAsyncClient`).
The client overrides `send()`, the single method every httpx request path
(`request`, `get`, ...) funnels through, so `DatasetteClient`, the direct
`MetadataCache` `/-/metadata.json` read, discovery probes, parent-PK lookups,
fragment joins, search fan-out (tables and passages) and the FTS warmer cannot
bypass it — they all share the one lifespan client.

Work classes and shares (all sizes come from `config.UPSTREAM_*`):

  direct      single-record / single-table lookups (`list_tables`,
              `describe_table`, `query_table`, `fetch`) and the single-flight
              metadata cache refreshes they depend on. May use ANY free slot,
              up to `total`; `direct_reserved` slots are never available to
              the other classes.
  search      broad work: search fan-out (table + passage targets),
              `list_databases` probes, and any caller that did not declare a
              class (the default — an unclassified fan-out can never eat the
              direct reserve; an unclassified lookup merely loses its
              reservation). Capped at `search_max = total - direct_reserved -
              background_max`.
  background  the FTS warmer. Capped at `background_max`, NEVER waits: it is
              refused (`UpstreamBusy`) when its share or the total is full, or
              while user traffic is queued / the search share is exhausted.

`search_max + background_max + direct_reserved == total`, so neither search
nor background work can ever consume the direct reserve, and background work
can never take a slot search needs.

Waiting is unbounded here BY DESIGN: the limiter never rejects or times out
user work (fast failure must not satisfy the latency target). Callers bound
the wait with their existing budgets — the search fan-out `move_on_after`
already wraps dispatch, so a queued target that runs out of budget is
cancelled and reported as a failure. An end-to-end request deadline can wrap
`slot()` the same way: every wait is an anyio checkpoint, so it is
cancellable, and every acquired slot is released on any exit (cancellation
included) by `AsyncExitStack` unwinding.

The limiter holds NO request data — counters only. `snapshot()` exposes
aggregate in-flight / queued gauges for the `upstream_admission` event
(`config.UPSTREAM_ADMISSION_FIELDS`).

Whole-search admission (`SearchAdmission`, owned by the limiter as
`limiter.search_admission`): a search takes one permit per target it is about
to dispatch, out of `search_max` permits, BEFORE it dispatches any. Searches
are admitted strictly in arrival order. An admitted search therefore finds a
slot for every target at once and finishes in about one upstream round trip.
Each permit is given back as soon as its target has finished, so a slow
target keeps one permit, not the whole search's. Without admission, a burst
gave every search a few slots each and they all ran out of time together.

Lock order — why this cannot deadlock or starve:

  1. A task waits for admission holding NOTHING: no upstream slot, no cache
     lock. (The search handler finishes discovery first; its metadata
     refreshes run in their own tasks.)
  2. A task holding admission permits may wait for slots; a task holding a
     slot never waits for admission. So the order is always admission ->
     slot, never the reverse, and there is no cycle.
  3. Every wait is bounded by the caller's request deadline, and every
     holder gives its permits back on any exit, cancellation included. A
     waiter whose weight fits (weights are clamped to the width) is reached
     in arrival order — a stream of small searches cannot overtake a large
     one that is waiting.

Direct lookups take no admission: they keep their reserved slots. Background
work yields while any search is waiting for admission (`under_user_load`).
"""

from __future__ import annotations

import contextvars
import heapq
import math
from collections import deque
from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass

import anyio
import httpx

DIRECT = "direct"
SEARCH = "search"
BACKGROUND = "background"
WORK_CLASSES: tuple[str, ...] = (DIRECT, SEARCH, BACKGROUND)

# Default = the shared (search) class: see module docstring for why.
_work_class: contextvars.ContextVar[str] = contextvars.ContextVar(
    "upstream_work_class", default=SEARCH
)


def current_work_class() -> str:
    """The work class of the current task (inherited by child tasks)."""
    return _work_class.get()


@contextmanager
def upstream_work_class(work_class: str) -> Iterator[None]:
    """Run the enclosed block (and tasks it spawns) under `work_class`."""
    if work_class not in WORK_CLASSES:
        raise ValueError("unknown upstream work class")
    token = _work_class.set(work_class)
    try:
        yield
    finally:
        _work_class.reset(token)


class UpstreamBusy(httpx.TransportError):
    """Background work refused so user traffic keeps the capacity.

    An httpx.TransportError so `DatasetteClient._request_with_retry` maps it
    like any other transport failure (no retry). Fixed literal message only.
    """


@dataclass
class Admission:
    """Outcome of one acquisition: did it have to wait, and for how long."""

    work_class: str
    waited: bool
    wait_ms: float


@dataclass
class AdmissionTally:
    """Per-tool-call aggregate, shared by reference with fan-out child tasks
    (they inherit the contextvar holding this object)."""

    upstream_requests: int = 0
    queued_requests: int = 0
    wait_ms_max: float = 0.0

    def record(self, admission: Admission) -> None:
        self.upstream_requests += 1
        if admission.waited:
            self.queued_requests += 1
            self.wait_ms_max = max(self.wait_ms_max, admission.wait_ms)


_tally: contextvars.ContextVar[AdmissionTally | None] = contextvars.ContextVar(
    "upstream_admission_tally", default=None
)


@contextmanager
def admission_tally() -> Iterator[AdmissionTally]:
    """Collect admissions made by the enclosed block (one tool call)."""
    tally = AdmissionTally()
    token = _tally.set(tally)
    try:
        yield tally
    finally:
        _tally.reset(token)


def record_admission(admission: Admission) -> None:
    tally = _tally.get()
    if tally is not None:
        tally.record(admission)


class SearchShed(Exception):
    """A search was refused admission: it could not start in time. Nothing
    was dispatched. Fixed literal message only — the caller raises the
    catalogued error."""


@dataclass
class SearchGrant:
    """Outcome of one whole-search admission."""

    weight: int
    waited: bool
    wait_ms: float
    token: int = 0


class _Holder:
    """An admitted search: the permits it still holds and the targets it
    still has to finish."""

    __slots__ = ("answered", "granted_at", "held", "targets")

    def __init__(self, granted_at: float, held: int, targets: int) -> None:
        self.granted_at = granted_at
        self.held = held
        self.targets = targets
        self.answered = False  # has it given a first permit back yet?


class _Waiter:
    __slots__ = (
        "admit_by",
        "event",
        "finish_by",
        "granted",
        "shed",
        "targets",
        "token",
        "weight",
    )

    def __init__(self, weight: int, targets: int, admit_by: float, finish_by: float) -> None:
        self.weight = weight
        self.targets = targets
        self.admit_by = admit_by  # latest time it may still be admitted
        self.finish_by = finish_by  # when its whole budget ends
        self.event = anyio.Event()
        self.granted = False
        self.shed = False
        self.token = 0


class SearchAdmission:
    """Weighted, first-come-first-served admission for whole searches.

    `width` permits; a search asks for one per target it is about to
    dispatch (clamped to 1..width) and is admitted when ALL of them are
    free. Counters and timestamps only: no request data is held.

    A permit stands for one upstream request the search may have in flight,
    so it is given back as soon as the target it was for has finished
    (`target_done`), not when the whole search has. One slow table in scope
    therefore keeps ONE permit, not the search's whole share, and the
    searches behind are not held up by it. Whatever is left is given back
    when the search ends, however it ends.

    Failing early: a waiter is refused as soon as it is clear it cannot be
    admitted by its latest start time — or would start so late that not
    even its quickest target could answer inside its budget — not only when
    its wait runs out. The one thing measured is how long admitted searches
    take to give their FIRST permit back (their quickest target), in the
    current busy period. The queue is projected forward with it on every
    arrival and every permit returned: every permit held now is assumed to
    come back that long after it was granted, then each waiter is started in
    turn and assumed to hold its permits that long too.

    The projection deliberately errs towards waiting: a permit held longer
    than that (a slow or hung target) is assumed to come back now, and
    nothing is refused before a first answer has been seen. So with uniform
    latencies it is exact, and behind a stall (every permit held by a slow
    target) nobody is refused early — they are refused when their own wait
    runs out. It is never used to refuse a search that could still return
    its quick targets.
    """

    # Weight of the newest search in the running mean time-to-first-answer.
    _QUICK_SMOOTHING = 0.5

    def __init__(self, width: int) -> None:
        if width < 1:
            raise ValueError("invalid search admission width")
        self.width = width
        self._in_use = 0
        self._waiters: deque[_Waiter] = deque()
        self._holders: dict[int, _Holder] = {}
        self._tokens = 0
        # Running mean of the time from admission to a search's FIRST
        # returned permit (its quickest target), this busy period.
        self._quick_s: float | None = None
        self.peak_in_use = 0
        self.admitted = 0
        self.shed = 0

    # -- gauges ------------------------------------------------------------

    @property
    def in_use(self) -> int:
        return self._in_use

    @property
    def waiting(self) -> int:
        return len(self._waiters)

    def snapshot(self) -> dict[str, int]:
        return {"in_use": self._in_use, "waiting": len(self._waiters)}

    @property
    def quick_s(self) -> float | None:
        """How long admitted searches have been taking to give their first
        permit back in the current busy period; None before any has."""
        return self._quick_s

    # -- permits -----------------------------------------------------------

    def _take(self, weight: int, targets: int) -> int:
        self._in_use += weight
        self.peak_in_use = max(self.peak_in_use, self._in_use)
        self._tokens += 1
        self._holders[self._tokens] = _Holder(anyio.current_time(), weight, targets)
        return self._tokens

    def _give_back(self, holder: _Holder, permits: int) -> None:
        """Return `permits` of a holder's permits; the first time, note how
        long the search took to get there."""
        if permits <= 0:
            return
        holder.held -= permits
        self._in_use -= permits
        if not holder.answered:
            holder.answered = True
            held_for = anyio.current_time() - holder.granted_at
            self._quick_s = (
                held_for
                if self._quick_s is None
                else (1 - self._QUICK_SMOOTHING) * self._quick_s + self._QUICK_SMOOTHING * held_for
            )

    def _permits_came_back(self) -> None:
        self._settle()
        if self._in_use == 0 and not self._waiters:
            # Idle again: the pace of a past busy period says nothing about
            # the next one, so the next burst starts without an estimate.
            self._quick_s = None

    def target_done(self, token: int) -> None:
        """One target of the search holding `token` has finished: give its
        permit back. A search whose weight was clamped to the width keeps
        its permits until it has fewer targets left than permits. A no-op
        once the search has been released."""
        holder = self._holders.get(token)
        if holder is None:
            return
        holder.targets -= 1
        self._give_back(holder, holder.held - max(holder.targets, 0))
        self._permits_came_back()

    def _release(self, token: int) -> None:
        holder = self._holders.pop(token)
        self._give_back(holder, holder.held)
        self._permits_came_back()

    # -- admission ---------------------------------------------------------

    def _grant(self) -> None:
        """Admit from the head while the head fits.

        Fairness rule: strict arrival order. Only the head can be admitted;
        a waiter behind it starts only once every waiter ahead of it has
        started or left (refused, cancelled, or out of time). A later, narrower
        search never overtakes a head that is still waiting, even when it
        would fit, so a stream of narrow searches cannot starve a wide one.
        The flip side: whenever a waiter leaves, the one behind may now be
        the head and fit, so EVERY path that removes a waiter runs a grant
        pass afterwards (`_settle`, also from `_abandon`). Between calls the queue is
        settled: either nobody waits or the head does not fit.
        """
        while self._waiters and self._in_use + self._waiters[0].weight <= self.width:
            waiter = self._waiters.popleft()
            waiter.token = self._take(waiter.weight, waiter.targets)
            waiter.granted = True
            waiter.event.set()

    def _settle(self) -> None:
        """Grant, then refuse hopeless waiters, and grant again whenever a
        refusal removed someone: the head that was refused may have been the
        only thing keeping a waiter that fits from starting. Terminates:
        every repeat follows the removal of at least one waiter."""
        self._grant()
        while self._shed_hopeless():
            self._grant()

    def _shed_hopeless(self) -> bool:
        """Refuse, now, every waiter whose projected start is past its
        latest start time, or leaves it less time than a search's quickest
        target has been taking before its budget ends (see class doc). In
        arrival order, so each waiter is measured against a queue that
        already excludes the ones refused before it. Returns whether any
        waiter was refused (the caller must then grant again)."""
        quick = self._quick_s
        if quick is None or not self._waiters:
            return False
        refused = False
        now = anyio.current_time()
        running = [
            (max(now, holder.granted_at + quick), holder.held)
            for holder in self._holders.values()
            if holder.held
        ]
        heapq.heapify(running)
        in_use = self._in_use
        clock = now
        for waiter in list(self._waiters):
            # Free permits for this waiter by letting running permits come
            # back, earliest first. (`running` always holds exactly `in_use`
            # permits, and a weight never exceeds the width, so it cannot
            # run dry here.)
            start, left, finished = clock, in_use, []
            while left + waiter.weight > self.width:
                finishes, weight = heapq.heappop(running)
                finished.append((finishes, weight))
                start = max(start, finishes)
                left -= weight
            if start > waiter.admit_by or start + quick >= waiter.finish_by:
                self._waiters.remove(waiter)
                waiter.shed = True
                waiter.event.set()
                refused = True
                # It never runs: the permits it would have waited for are
                # still held as far as the waiters behind it are concerned.
                for item in finished:
                    heapq.heappush(running, item)
                continue
            clock = start
            in_use = left + waiter.weight
            heapq.heappush(running, (start + quick, waiter.weight))
        return refused

    def _abandon(self, waiter: _Waiter) -> None:
        """A waiter is leaving without running (cancelled, or out of time)."""
        if waiter.granted:
            # Granted in the same instant it gave up: hand the permits on
            # (it never ran, so it says nothing about the pace).
            self._in_use -= self._holders.pop(waiter.token).held
        elif not waiter.shed:
            self._waiters.remove(waiter)
        # It may have been the head that everyone behind was waiting on, and
        # the new head may be one that can no longer finish in its budget:
        # settle (grant, refuse the hopeless, grant again), as every other
        # path that removes a waiter or returns permits does.
        self._settle()

    async def _acquire(
        self, weight: int, targets: int, max_wait_s: float | None, run_within_s: float | None
    ) -> SearchGrant:
        if not self._waiters and self._in_use + weight <= self.width:
            token = self._take(weight, targets)
            return SearchGrant(weight=weight, waited=False, wait_ms=0.0, token=token)
        started = anyio.current_time()
        wait_s = math.inf if max_wait_s is None else max(0.0, max_wait_s)
        if wait_s <= 0.0:
            raise SearchShed("search capacity is busy")
        waiter = _Waiter(
            weight,
            targets,
            admit_by=started + wait_s,
            finish_by=math.inf if run_within_s is None else started + run_within_s,
        )
        self._waiters.append(waiter)
        # Refusing a hopeless head here may let this arrival (or a waiter
        # between) start at once: settle, don't just shed.
        self._settle()
        if waiter.shed:
            raise SearchShed("search capacity is busy")
        if waiter.granted:
            # Admitted on arrival, after the head ahead of it was refused: it
            # never waited.
            return SearchGrant(weight=weight, waited=False, wait_ms=0.0, token=waiter.token)
        try:
            with anyio.move_on_after(None if max_wait_s is None else wait_s):
                await waiter.event.wait()
        except BaseException:
            # Cancelled from outside while waiting. Leave nothing behind.
            self._abandon(waiter)
            raise
        if not waiter.granted:
            if not waiter.shed:
                self._abandon(waiter)  # its own wait ran out
            raise SearchShed("search capacity is busy")
        return SearchGrant(
            weight=weight,
            waited=True,
            wait_ms=round((anyio.current_time() - started) * 1000, 3),
            token=waiter.token,
        )

    @asynccontextmanager
    async def admit(
        self,
        weight: int,
        *,
        max_wait_s: float | None = None,
        run_within_s: float | None = None,
    ) -> AsyncIterator[SearchGrant]:
        """Hold one permit per target (`weight` of them) for the enclosed
        fan-out; call `target_done(grant.token)` as each target finishes.

        Waits at most `max_wait_s` (None = until cancelled); `run_within_s`
        is the caller's whole budget for waiting AND running (None = no
        limit). Raises `SearchShed` as soon as it is clear the search cannot
        start within the wait, or not early enough to finish within the
        budget — possibly at once — and at the latest when the wait runs
        out. Cancellation-safe: a task cancelled while waiting holds
        nothing, and a holder gives back whatever it still holds on any
        exit.
        """
        targets = max(1, weight)
        try:
            grant = await self._acquire(min(targets, self.width), targets, max_wait_s, run_within_s)
        except SearchShed:
            self.shed += 1
            raise
        self.admitted += 1
        try:
            yield grant
        finally:
            self._release(grant.token)


class UpstreamLimiter:
    """Bounded, class-aware admission for upstream requests. See module doc."""

    def __init__(self, *, total: int, direct_reserved: int, background_max: int) -> None:
        search_max = total - direct_reserved - background_max
        if direct_reserved < 1 or background_max < 1 or search_max < 1:
            raise ValueError("invalid upstream limiter shares")
        self.total = total
        self.direct_reserved = direct_reserved
        self.background_max = background_max
        self.search_max = search_max
        self._total_sem = anyio.Semaphore(total)
        self._search_sem = anyio.Semaphore(search_max)
        self._background_sem = anyio.Semaphore(background_max)
        self._in_flight = dict.fromkeys(WORK_CLASSES, 0)
        self._queued = dict.fromkeys(WORK_CLASSES, 0)
        self.peak_in_flight = 0
        self.background_refusals = 0
        # Whole-search admission: as wide as the search share, so an admitted
        # search's targets all fit in it (see module doc).
        self.search_admission = SearchAdmission(search_max)

    # -- gauges ------------------------------------------------------------

    def in_flight(self, work_class: str) -> int:
        return self._in_flight[work_class]

    def queued(self, work_class: str) -> int:
        return self._queued[work_class]

    @property
    def in_flight_total(self) -> int:
        return sum(self._in_flight.values())

    @property
    def queued_total(self) -> int:
        return sum(self._queued.values())

    def under_user_load(self) -> bool:
        """True while user work is queued — for a slot or for whole-search
        admission — or the search share is exhausted: the condition under
        which background work must yield."""
        return (
            self._queued[DIRECT] > 0
            or self._queued[SEARCH] > 0
            or self._in_flight[SEARCH] >= self.search_max
            or self.search_admission.waiting > 0
        )

    def snapshot(self) -> dict[str, int]:
        """Aggregate counters only — never request data."""
        return {"in_flight": self.in_flight_total, "queued": self.queued_total}

    # -- admission ---------------------------------------------------------

    async def _enter(self, stack: AsyncExitStack, sem: anyio.Semaphore) -> bool:
        """Acquire `sem` (released by `stack`); return True if it blocked."""
        try:
            sem.acquire_nowait()
        except anyio.WouldBlock:
            await stack.enter_async_context(sem)
            return True
        stack.callback(sem.release)
        return False

    def _enter_background(self, stack: AsyncExitStack) -> None:
        if self.under_user_load():
            self.background_refusals += 1
            raise UpstreamBusy("upstream capacity reserved for user traffic")
        try:
            self._background_sem.acquire_nowait()
            stack.callback(self._background_sem.release)
            self._total_sem.acquire_nowait()
            stack.callback(self._total_sem.release)
        except anyio.WouldBlock:
            self.background_refusals += 1
            raise UpstreamBusy("upstream capacity reserved for user traffic") from None

    @asynccontextmanager
    async def slot(self, work_class: str | None = None) -> AsyncIterator[Admission]:
        """Hold one upstream slot for the enclosed request.

        Cancellation-safe: a task cancelled while waiting holds nothing; a
        task cancelled while holding (or between hand-off and resumption —
        anyio's Semaphore covers that race) releases on unwind.
        """
        cls = work_class or current_work_class()
        if cls not in WORK_CLASSES:
            raise ValueError("unknown upstream work class")
        started = anyio.current_time()
        async with AsyncExitStack() as stack:
            if cls == BACKGROUND:
                self._enter_background(stack)
                waited = False
            else:
                self._queued[cls] += 1
                try:
                    waited = False
                    if cls == SEARCH:
                        waited = await self._enter(stack, self._search_sem)
                    waited = await self._enter(stack, self._total_sem) or waited
                finally:
                    self._queued[cls] -= 1
            admission = Admission(
                work_class=cls,
                waited=waited,
                wait_ms=round((anyio.current_time() - started) * 1000, 3) if waited else 0.0,
            )
            self._in_flight[cls] += 1
            self.peak_in_flight = max(self.peak_in_flight, self.in_flight_total)
            try:
                yield admission
            finally:
                self._in_flight[cls] -= 1


__all__ = [
    "BACKGROUND",
    "DIRECT",
    "SEARCH",
    "WORK_CLASSES",
    "Admission",
    "AdmissionTally",
    "SearchAdmission",
    "SearchGrant",
    "SearchShed",
    "UpstreamBusy",
    "UpstreamLimiter",
    "admission_tally",
    "current_work_class",
    "record_admission",
    "upstream_work_class",
]
