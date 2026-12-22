"""
One end-to-end deadline per tool call — PERF-1 (acceptance-matrix row 12).

`DeadlineMiddleware` (core/middleware/deadline.py) opens ONE request deadline
when a tool call starts. It is held in a contextvar, so everything the call
does — and every task it spawns — can see how much time is left:

    remaining()            seconds left, or None when no deadline is bound
                           (a handler called directly, e.g. in a unit test)
    clamp(configured)      min(configured, remaining - reserve), never < 0
    budget(configured)     run a block under that clamped budget: a cancel
                           scope, plus a narrower deadline for the block

Nothing here knows about tools or upstream. Budgets only ever shrink: an
inner budget cannot outlive the deadline it was opened under.

Expiry is always decided by the scope that owns the budget
(`scope.cancelled_caught`), never by catching a cancellation: a cancellation
that comes from outside — the client disconnected, the server is shutting
down — passes through every budget untouched.

The clock is `anyio.current_time()` (the event loop's monotonic clock), the
same clock the cancel scopes use.
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import anyio
import structlog

logger = structlog.get_logger()


@dataclass(frozen=True)
class Deadline:
    """An absolute point on the event-loop clock, and the budget it ends."""

    expires_at: float
    budget_s: float
    started_at: float

    @property
    def remaining(self) -> float:
        return max(0.0, self.expires_at - anyio.current_time())

    @property
    def elapsed(self) -> float:
        return max(0.0, anyio.current_time() - self.started_at)


_current: contextvars.ContextVar[Deadline | None] = contextvars.ContextVar(
    "current_deadline", default=None
)
# The outermost deadline of this task tree: the request deadline itself.
_request: contextvars.ContextVar[Deadline | None] = contextvars.ContextVar(
    "request_deadline", default=None
)


def current() -> Deadline | None:
    """The innermost deadline bound for this task, if any."""
    return _current.get()


def remaining() -> float | None:
    """Seconds left before the innermost deadline; None when none is bound."""
    deadline = _current.get()
    return None if deadline is None else deadline.remaining


def clamp(configured: float, *, reserve: float = 0.0) -> float:
    """A sub-budget: `configured`, cut to what is left after keeping
    `reserve` seconds back. Never negative. With no deadline bound it is
    `configured` unchanged."""
    left = remaining()
    if left is None:
        return max(0.0, configured)
    return max(0.0, min(configured, left - reserve))


@contextmanager
def budget(configured: float, *, reserve: float = 0.0) -> Iterator[anyio.CancelScope]:
    """Run the enclosed block for at most `clamp(configured, reserve=reserve)`
    seconds. The block (and tasks it spawns) sees the narrower deadline.

    Yields the cancel scope: `scope.cancelled_caught` is True afterwards
    exactly when THIS budget ran out. A cancellation from outside is not
    caught here and propagates.
    """
    seconds = clamp(configured, reserve=reserve)
    now = anyio.current_time()
    inner = Deadline(expires_at=now + seconds, budget_s=seconds, started_at=now)
    token = _current.set(inner)
    request_token = _request.set(inner) if _request.get() is None else None
    try:
        with anyio.move_on_after(seconds) as scope:
            yield scope
    finally:
        if request_token is not None:
            _request.reset(request_token)
        _current.reset(token)


def emit_request_budget(
    tool: str,
    outcome: str,
    *,
    admission_wait_ms: int = 0,
    admission_weight: int = 0,
    admission_in_use: int = 0,
    admission_waiting: int = 0,
    request: Deadline | None = None,
) -> None:
    """The one aggregate admission / deadline event of a tool call (fields
    locked in `config.REQUEST_BUDGET_FIELDS`; request_id and ip_prefix come
    from the contextvars). Durations and counts only — never request data.

    `budget_ms` / `elapsed_ms` describe the REQUEST deadline (the outermost
    one), whichever inner budget is current when this is called; `request`
    names it explicitly for a caller that has already left it.
    """
    request = request or _request.get()
    logger.info(
        "request_budget",
        tool=tool,
        outcome=outcome,
        budget_ms=0 if request is None else int(request.budget_s * 1000),
        elapsed_ms=0 if request is None else int(request.elapsed * 1000),
        admission_wait_ms=admission_wait_ms,
        admission_weight=admission_weight,
        admission_in_use=admission_in_use,
        admission_waiting=admission_waiting,
    )


__all__ = ["Deadline", "budget", "clamp", "current", "emit_request_budget", "remaining"]
