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
"""

from __future__ import annotations

import contextvars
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
        """True while user work is queued or the search share is exhausted —
        the condition under which background work must yield."""
        return (
            self._queued[DIRECT] > 0
            or self._queued[SEARCH] > 0
            or self._in_flight[SEARCH] >= self.search_max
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
    "UpstreamBusy",
    "UpstreamLimiter",
    "admission_tally",
    "current_work_class",
    "record_admission",
    "upstream_work_class",
]
