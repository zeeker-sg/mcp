"""A virtual-time asyncio event loop for deterministic timing tests (PERF-1).

Time on this loop is a counter, not the wall clock: when every task is
waiting on a timer, the loop jumps straight to the next timer instead of
sleeping. So `asyncio.sleep(0.2)`, an `anyio` deadline and
`anyio.current_time()` all behave exactly as they would in real time, but a
three-second scenario runs in milliseconds and CPU time never counts — the
same burst gives the same numbers on any machine.

Only for code with no real I/O (the in-memory MCP client and a MockTransport
upstream): a real socket or a worker thread would not move this clock.

    result = run_virtual(lambda: run_burst(latency_s=0.2, clock=virtual_now))
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

T = TypeVar("T")


class VirtualClockLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        super().__init__()
        self._virtual_now = 0.0
        real_select = self._selector.select

        def select(timeout: float | None = None):
            # The loop asks to sleep `timeout` seconds until its next timer:
            # jump there instead. (None = no timer at all: just poll.)
            if timeout:
                self._virtual_now += timeout
            return real_select(0)

        self._selector.select = select  # type: ignore[method-assign]

    def time(self) -> float:
        return self._virtual_now


def virtual_now() -> float:
    """The running loop's clock (seconds) — pass as `clock=`."""
    return asyncio.get_running_loop().time()


def run_virtual(make: Callable[[], Awaitable[T]]) -> T:
    """Run `make()` to completion on a fresh virtual-time loop."""
    with asyncio.Runner(loop_factory=VirtualClockLoop) as runner:
        return runner.run(make())  # type: ignore[arg-type]
