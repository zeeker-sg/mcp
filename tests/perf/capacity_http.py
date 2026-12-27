"""Run the capacity workload over real HTTP against a STAGING server.

The same tool classes, the same verification and the same gate as the
in-process run (tests/perf/capacity.py), but through the deployed transport:
streamable HTTP MCP, JSON-RPC `tools/call` on `<target>/mcp/`, stateless
(no initialize), the way scripts/soak/run_soak.py already drives it.

What this module will never do:

* run against production. `check_target` refuses `mcp.zeeker.sg` and every
  host that is not recognisably a staging or loopback host. There is no
  override flag.
* evade a rate limit. It sends no `X-Forwarded-For`, no `X-Soak-Bypass`, no
  rotating identity, and never retries. A 429 stops the run and the run is
  reported INVALID (the server throttled the harness, so it measured the
  limiter, not capacity). It reads nothing from the server but `tools/call`
  answers: what only the server knows (its upstream pool timeouts, its RSS)
  is supplied by the operator (`ServerFigures`) or reported unknown.
* call an incomplete, partial or unverifiable run a PASS. See `Findings` and
  VERDICTS: only a complete gate-shaped run with every criterion known passes.
* start a run its declared quota cannot carry. `plan_quota` does the
  arithmetic first; a plan beyond the declared limits is refused.

PRD section 6: "Use independent test identities or a private load harness to
isolate capacity from anonymous quotas. Exercise the real quota policy
separately in staging... No production bypass." So a full 50-concurrency,
30-minute run is only possible against a staging instance whose limits for
this runner have been raised or isolated by the operator, declared here with
--limit-* so the arithmetic is checked against what the instance enforces.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

from mcp_zeeker import config
from tests.perf.capacity import (
    CONCURRENCY,
    GATE_COMPLETE_RATE,
    GATE_P50_MS,
    GATE_P95_MS,
    GATE_RSS_MB,
    GateRow,
    Outcome,
    PhaseStats,
    Raw,
    Reference,
    ToolClass,
    _mix_members,
    classify,
    error_code,
    expected_refusal,
    gate_row,
    is_refused_by_design,
    make_reference,
    mixed_stream,
    tool_classes,
)

# -- the target guard ---------------------------------------------------------------

PRODUCTION_HOSTS = frozenset({"mcp.zeeker.sg", "data.zeeker.sg", "zeeker.sg", "www.zeeker.sg"})
STAGING_LABEL = re.compile(r"^(staging|stage|stg|dev|test|qa|sandbox|preview)([-_0-9].*)?$")


class TargetRefused(ValueError):
    """The target is not an acceptable load-test target."""


@dataclass(frozen=True)
class Target:
    host: str
    base_url: str  # scheme://host[:port], no path

    @property
    def mcp_url(self) -> str:
        return f"{self.base_url}/mcp/"


def _is_loopback(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_target(url: str | None) -> Target:
    """Accept a staging or loopback target; refuse everything else.

    The host must be passed explicitly (no default). A seatbelt against
    pointing the harness at production by mistake, not a security boundary.
    """
    if not url:
        raise TargetRefused("--target-url is required: pass the staging host explicitly")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise TargetRefused("the target URL has no host")
    if parts.username or parts.password:
        raise TargetRefused("credentials in the target URL are not accepted")
    if parts.query or parts.fragment or parts.path not in ("", "/", "/mcp", "/mcp/"):
        raise TargetRefused("pass the server root (scheme://host[:port]) with no path or query")
    if host in PRODUCTION_HOSTS:
        raise TargetRefused(
            f"{host} is production: refused. There is no production override; use a staging host"
        )
    labels = host.split(".")
    staging = _is_loopback(host) or any(STAGING_LABEL.match(label) for label in labels)
    if (host == "zeeker.sg" or host.endswith(".zeeker.sg")) and not (
        any(STAGING_LABEL.match(label) for label in labels)
    ):
        raise TargetRefused(f"{host} is a zeeker.sg host without a staging label: refused")
    if not staging:
        raise TargetRefused(
            f"{host} is not recognisably a staging host (a label such as staging, stage, stg, "
            "dev, test, qa, sandbox or preview) or loopback: refused"
        )
    if parts.scheme not in ("http", "https") or (parts.scheme == "http" and not _is_loopback(host)):
        raise TargetRefused("use https (plain http only for loopback)")
    port = f":{parts.port}" if parts.port else ""
    host_part = f"[{host}]" if ":" in host else host
    return Target(host, f"{parts.scheme}://{host_part}{port}")


# -- quota arithmetic ---------------------------------------------------------------


@dataclass(frozen=True)
class Limits:
    burst: int
    per_minute: int
    per_day: int

    @classmethod
    def anonymous(cls) -> Limits:
        return cls(
            config.RATE_BURST,
            int(config.RATE_SUSTAINED_PER_SECOND * 60),
            config.RATE_DAILY_LIMIT,
        )


@dataclass(frozen=True)
class QuotaPlan:
    concurrency: int
    duration_s: float
    expected_latency_ms: float
    rate_per_minute: float | None  # None: closed loop at full speed
    cold_requests: int
    burst_requests: int
    limits: Limits

    @property
    def steady_per_minute(self) -> float:
        if self.rate_per_minute is not None:
            return self.rate_per_minute
        return self.concurrency * 60_000 / self.expected_latency_ms

    @property
    def steady_requests(self) -> int:
        return math.ceil(self.steady_per_minute * self.duration_s / 60)

    @property
    def total_requests(self) -> int:
        return self.cold_requests + self.steady_requests + self.burst_requests

    def problems(self) -> list[str]:
        out = []
        if self.burst_requests > self.limits.burst:
            out.append(
                f"burst of {self.burst_requests} exceeds the declared burst limit {self.limits.burst}"  # noqa: E501
            )
        if self.duration_s > 0 and self.steady_per_minute > self.limits.per_minute:
            out.append(
                f"steady rate {self.steady_per_minute:,.0f}/min exceeds the declared "
                f"{self.limits.per_minute:,}/min"
            )
        if self.total_requests > self.limits.per_day:
            out.append(
                f"{self.total_requests:,} requests exceed the declared {self.limits.per_day:,}/day"
            )
        return out

    def text(self) -> str:
        a = Limits.anonymous()
        lines = [
            "Quota arithmetic (nothing is sent until this fits):",
            f"  plan: {self.cold_requests} cold-sample calls + {self.concurrency} workers for "
            f"{self.duration_s:g} s at "
            + (
                f"a paced {self.rate_per_minute:g}/min"
                if self.rate_per_minute is not None
                else f"full speed (~{self.expected_latency_ms:g} ms each = "
                f"{self.steady_per_minute:,.0f}/min)"
            )
            + f" + a burst of {self.burst_requests}",
            f"  = about {self.total_requests:,} requests ({self.steady_requests:,} steady)",
            f"  declared limits for this runner: burst {self.limits.burst}, "
            f"{self.limits.per_minute:,}/min, {self.limits.per_day:,}/day",
            f"  anonymous per-IP limits: burst {a.burst}, {a.per_minute}/min, {a.per_day:,}/day "
            f"-> this plan is {self.total_requests / a.per_day:,.1f}x the anonymous daily "
            "allowance from one IP",
        ]
        problems = self.problems()
        if problems:
            lines += [f"  REFUSED: {p}" for p in problems]
            lines.append(
                "  Capacity must be isolated from the anonymous quotas (PRD section 6): run "
                "against a staging instance configured with a private harness allowance or "
                "per-identity quotas, declare its limits with --limit-burst/--limit-per-minute/"
                "--limit-per-day, or lower --concurrency/--duration/--rate-per-minute. "
                "There is no bypass."
            )
        else:
            lines.append("  fits the declared limits")
        return "\n".join(lines)


def plan_quota(
    *,
    concurrency: int,
    duration_s: float,
    expected_latency_ms: float = 300.0,
    rate_per_minute: float | None = None,
    cold_requests: int,
    burst_requests: int,
    limits: Limits,
) -> QuotaPlan:
    rate_per_minute = check_rate(rate_per_minute)
    if (
        isinstance(duration_s, bool)
        or not isinstance(duration_s, (int, float))
        or not math.isfinite(duration_s)
        or duration_s < 0
    ):
        raise BadRate("the steady-state duration must be a finite number of seconds >= 0")
    if (
        isinstance(expected_latency_ms, bool)
        or not isinstance(expected_latency_ms, (int, float))
        or not math.isfinite(expected_latency_ms)
        or expected_latency_ms <= 0
    ):
        raise BadRate("the expected latency must be a finite number of milliseconds > 0")
    return QuotaPlan(
        concurrency,
        duration_s,
        max(expected_latency_ms, 1.0),
        rate_per_minute,
        cold_requests,
        burst_requests,
        limits,
    )


# -- requests and responses ---------------------------------------------------------


def request_headers() -> dict[str, str]:
    """Exactly what the harness sends. Deliberately no X-Forwarded-For and no
    X-Soak-Bypass: the server sees the runner as the anonymous client it is."""
    return {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        "user-agent": "zeeker-load-report/1 (capacity test)",
    }


def build_call(cls: ToolClass, request_id: int) -> bytes:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": cls.tool, "arguments": cls.args},
        }
    ).encode()


def _jsonrpc_payload(content_type: str, body: str) -> dict | None:
    if "text/event-stream" in content_type:
        last = None
        for line in body.splitlines():
            if line.startswith("data:"):
                try:
                    last = json.loads(line[5:].strip())
                except ValueError:
                    continue
        return last
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def parse_response(status: int, content_type: str, body: str) -> Raw:
    """An HTTP answer to a `tools/call`, in the shape the verifier reads."""
    if status == 429:
        return Raw(True, None, "rate_limited: HTTP 429", transport_error="rate_limited")
    if status >= 500:
        return Raw(True, None, f"http_{status}: server error", transport_error=f"http_{status}")
    if status >= 400:
        return Raw(True, None, f"http_{status}: rejected", transport_error=f"http_{status}")
    payload = _jsonrpc_payload(content_type, body)
    if payload is None:
        return Raw(True, None, "malformed: no JSON-RPC payload", transport_error="malformed")
    if "error" in payload:
        code = (payload["error"] or {}).get("code")
        return Raw(True, None, f"jsonrpc_{code}: protocol error", transport_error=f"jsonrpc_{code}")
    result = payload.get("result") or {}
    content = result.get("content") or []
    text = content[0].get("text", "") if content else ""
    return Raw(bool(result.get("isError")), result.get("structuredContent"), text)


# -- pacing ---------------------------------------------------------------------------


class BadRate(ValueError):
    """A pacing rate or duration that is not a finite number in range."""


def check_rate(per_minute: float | None) -> float | None:
    """None (closed loop, unpaced) or a finite rate > 0. Zero, negative, NaN and
    infinite rates are refused: none of them is a pace, and a falsy rate used
    to switch pacing off silently."""
    if per_minute is None:
        return None
    if (
        isinstance(per_minute, bool)
        or not isinstance(per_minute, (int, float))
        or not math.isfinite(per_minute)
        or per_minute <= 0
    ):
        raise BadRate("the steady-state rate must be a finite number of calls per minute > 0")
    return float(per_minute)


async def sleep_unless_stopped(
    delay: float, stop: asyncio.Event, sleep: Callable[[float], Awaitable[None]]
) -> bool:
    """Sleep `delay` with the injected `sleep`, or until `stop` is set, whichever
    comes first. True if the sleep ran out with `stop` still clear."""
    if stop.is_set():
        return False
    if delay <= 0:
        return True
    sleeper = asyncio.ensure_future(sleep(delay))
    stopper = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait({sleeper, stopper}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in (sleeper, stopper):
            if not t.done():
                t.cancel()
        await asyncio.gather(sleeper, stopper, return_exceptions=True)
    return not stop.is_set()


class Pacer:
    """Hands out send slots for the steady state, shared by all workers.

    Invariant (R14): no slot at or after `deadline`, and in a paced run no more
    than `budget` slots (the plan's `steady_requests`), so a paced steady state
    never sends after its window and never sends more than the rate allows
    (sent <= planned), whatever the number of workers. A slot is reserved only
    when it fits; a wait for it is interrupted by `stop`; and the clock is read
    again after the wait. Unpaced (rate None): slots are immediate, only the
    deadline applies (a closed loop's count is an estimate, not a bound).
    """

    def __init__(
        self,
        per_minute: float | None,
        *,
        clock: Callable[[], float] = time.perf_counter,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        deadline: float = math.inf,
        budget: int | None = None,
    ) -> None:
        rate = check_rate(per_minute)
        self._gap = 60.0 / rate if rate is not None else 0.0
        self._clock, self._sleep = clock, sleep
        self._deadline = deadline
        self._budget = budget if rate is not None else None
        self._next: float | None = None
        self.reserved = 0

    def reserve(self) -> float | None:
        """The next free slot (absolute clock time), or None if none fits."""
        now = self._clock()
        slot = now if self._next is None else max(self._next, now)
        if slot >= self._deadline:
            return None
        if self._budget is not None:
            if self.reserved >= self._budget:
                return None
        self.reserved += 1
        self._next = slot + self._gap
        return slot

    async def wait(self, stop: asyncio.Event | None = None) -> bool:
        """Wait for this worker's slot. False: no slot fits (window over, rate
        spent) or the run was stopped meanwhile; the caller must not send."""
        stop = stop or asyncio.Event()
        if stop.is_set():
            return False
        slot = self.reserve()
        if slot is None:
            return False
        if not await sleep_unless_stopped(slot - self._clock(), stop, self._sleep):
            return False
        return self._clock() < self._deadline


# -- the gate's scope and the server's own figures --------------------------------------

# PRD section 6: "a 30-minute steady-state run per catalog size in staging, plus cold-start
# samples and a search-heavy burst", 50 concurrent requests in one worker.
GATE_DURATION_S = 1800.0

# Verdicts, strongest first, and the exit code of each. Only a gate PASS exits 0.
#   INVALID          the run is not a measurement (stopped early, throttled, nothing sent,
#                    a requested phase or class missing, the harness itself failed)
#   DIAGNOSTIC       the run did what was asked, but what was asked is less than the gate
#                    (cold-only, short, fewer workers, paced, capped, a class subset)
#   FAIL             a measured criterion fails
#   NOT_ESTABLISHED  every measured criterion passes, but one the harness cannot see is
#                    unknown (server-side pool timeouts, server RSS, a declared cold start)
#   PASS             the gate run is complete and every criterion is known and passes
VERDICTS = ("INVALID", "DIAGNOSTIC", "FAIL", "NOT_ESTABLISHED", "PASS")
EXIT_CODES = {"PASS": 0, "FAIL": 1, "INVALID": 3, "DIAGNOSTIC": 4, "NOT_ESTABLISHED": 5}
EXIT_REFUSED = 2  # refused target, plan or input; bad usage

SERVER_FIGURE_KEYS = ("pool_timeouts", "peak_rss_mb")


class BadServerFigures(ValueError):
    """The operator-supplied server figures are not usable."""


@dataclass(frozen=True)
class ServerFigures:
    """What only the server can know, for --target-url runs (operator-supplied).

    pool_timeouts  number of `upstream_pool_timeout` events the staging server logged
                   inside the run window (`pool_timeouts_from_log` counts them), or the
                   last in-window `pool_timeouts_total` minus a reading of that counter
                   taken BEFORE the run started. Never the last minus the first
                   in-window event: the counter is incremented before each event is
                   logged, so a single timeout would count as zero.
    peak_rss_mb    the server process's peak resident set during the run, in MB
    None = not supplied = unknown: the criterion is not established.
    """

    pool_timeouts: int | None = None
    peak_rss_mb: float | None = None

    @classmethod
    def parse(cls, data: object) -> ServerFigures:
        if not isinstance(data, dict):
            raise BadServerFigures("server figures must be a JSON object")
        unknown = set(data) - set(SERVER_FIGURE_KEYS)
        if unknown:
            raise BadServerFigures(
                "server figures accept only the keys " + ", ".join(SERVER_FIGURE_KEYS)
            )
        pool = data.get("pool_timeouts")
        rss = data.get("peak_rss_mb")
        if pool is not None and (type(pool) is not int or pool < 0):
            raise BadServerFigures("pool_timeouts must be a whole number >= 0")
        if rss is not None and (
            type(rss) not in (int, float) or not math.isfinite(rss) or rss <= 0
        ):
            raise BadServerFigures("peak_rss_mb must be a number > 0")
        return cls(pool, None if rss is None else float(rss))

    @classmethod
    def load(cls, path: str) -> ServerFigures:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError) as exc:
            raise BadServerFigures(
                f"cannot read the server figures file ({type(exc).__name__})"
            ) from None
        return cls.parse(data)

    def to_dict(self) -> dict:
        return {"pool_timeouts": self.pool_timeouts, "peak_rss_mb": self.peak_rss_mb}

    def with_pool_timeouts(self, count: int | None) -> ServerFigures:
        """These figures with the pool-timeout count from the server log. Given
        twice (a figures file AND a log) is refused: one source per figure."""
        if self.pool_timeouts is not None:
            raise BadServerFigures(
                "pool_timeouts given twice (--server-metrics and --server-log): give one"
            )
        return replace(self, pool_timeouts=count)


@dataclass(frozen=True)
class Findings:
    """Everything that decides a verdict, by kind (see VERDICTS)."""

    invalid: tuple[str, ...] = ()
    diagnostic: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    unknown: tuple[str, ...] = ()

    def __add__(self, other: Findings) -> Findings:
        return Findings(
            self.invalid + other.invalid,
            self.diagnostic + other.diagnostic,
            self.failed + other.failed,
            self.unknown + other.unknown,
        )

    @property
    def status(self) -> str:
        if self.invalid:
            return "INVALID"
        if self.diagnostic:
            return "DIAGNOSTIC"
        if self.failed:
            return "FAIL"
        if self.unknown:
            return "NOT_ESTABLISHED"
        return "PASS"

    def reasons(self) -> list[str]:
        return (
            [f"invalid: {r}" for r in self.invalid]
            + [f"diagnostic only: {r}" for r in self.diagnostic]
            + [f"fails: {r}" for r in self.failed]
            + [f"unknown: {r}" for r in self.unknown]
        )

    def to_dict(self) -> dict:
        return {k: list(getattr(self, k)) for k in ("invalid", "diagnostic", "failed", "unknown")}

    @classmethod
    def from_dict(cls, data: object) -> Findings:
        keys = ("invalid", "diagnostic", "failed", "unknown")
        if not isinstance(data, dict) or set(data) != set(keys):
            raise BadServerFigures("the run file has no recorded run findings")
        for k in keys:
            if not isinstance(data[k], list) or not all(isinstance(v, str) for v in data[k]):
                raise BadServerFigures("the run file has no recorded run findings")
        return cls(*(tuple(data[k]) for k in keys))


POOL_TIMEOUT_EVENT = "upstream_pool_timeout"


def _record_time(record: dict) -> float | None:
    stamp = record.get("timestamp")
    if not isinstance(stamp, str):
        return None
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def pool_timeouts_from_log(
    lines: Iterable[str],
    *,
    start: float | None = None,
    end: float | None = None,
    slack_s: float = 60.0,
) -> int | None:
    """Count the server's `upstream_pool_timeout` events inside the run window.

    `lines` is the staging server's structured JSON log (one record per line, as
    `core/logging.py` renders it). `start`/`end` are the run window in UTC epoch
    seconds (recorded in the run file); without them every record counts (the
    operator cut the log to the window). The window is widened by `slack_s` on
    both sides for clock skew between the runner and the server: that can only
    count an extra event, never miss one.

    Returns the count of events. Zero is returned only when the log COVERS
    the window: a server record within `slack_s` of its start and one within
    `slack_s` of its end (a log rotated, cut or started mid-run has lost what
    the rest of the run logged). Otherwise, with no event found, None: missing
    telemetry is unknown, never zero. Any event found is counted, covered or
    not (it already fails the zero-timeout criterion). An event whose time
    cannot be read is counted (fail safe).
    """
    lo = None if start is None else start - slack_s
    hi = None if end is None else end + slack_s
    records = events = 0
    first = last = None
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or "event" not in record:
            continue
        at = _record_time(record)
        is_event = record.get("event") == POOL_TIMEOUT_EVENT
        if at is None:
            if is_event:
                records += 1
                events += 1
            continue
        if (lo is not None and at < lo) or (hi is not None and at > hi):
            continue
        records += 1
        events += is_event
        first = at if first is None else min(first, at)
        last = at if last is None else max(last, at)
    if events:
        return events
    if not records:
        return None
    if start is not None and (first is None or first > start + slack_s):
        return None
    if end is not None and (last is None or last < end - slack_s):
        return None
    return 0


def load_pool_timeouts_from_log(
    path: str, *, start: float | None, end: float | None, slack_s: float = 60.0
) -> int | None:
    """`pool_timeouts_from_log` over a file; an unreadable file is BadServerFigures."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return pool_timeouts_from_log(f, start=start, end=end, slack_s=slack_s)
    except OSError as exc:
        raise BadServerFigures(f"cannot read the server log ({type(exc).__name__})") from None


def server_findings(server: ServerFigures) -> Findings:
    """The criteria only the server can answer: zero upstream pool timeouts and
    RSS below the gate. Missing = unknown, never assumed to pass."""
    failed, unknown = [], []
    if server.pool_timeouts is None:
        unknown.append(
            "server-side upstream pool timeouts not supplied or no server telemetry in the "
            "run window (count the server's `upstream_pool_timeout` events inside the run "
            "window: --server-log, or --server-metrics)"
        )
    elif server.pool_timeouts:
        failed.append(f"server logged {server.pool_timeouts} upstream pool timeouts (gate: zero)")
    if server.peak_rss_mb is None:
        unknown.append("server peak RSS not supplied (--server-metrics peak_rss_mb)")
    elif server.peak_rss_mb >= GATE_RSS_MB:
        failed.append(f"server peak RSS {server.peak_rss_mb:.0f} MB >= {GATE_RSS_MB:.0f} MB")
    return Findings(failed=tuple(failed), unknown=tuple(unknown))


def combine_verdict(run: Findings, server: ServerFigures) -> tuple[str, list[str]]:
    findings = run + server_findings(server)
    return findings.status, findings.reasons()


# -- the run ----------------------------------------------------------------------------


@dataclass
class HttpReport:
    target: str
    plan: QuotaPlan
    fresh_server_declared: bool
    cold: dict[str, PhaseStats] = field(default_factory=dict)
    steady: dict[str, PhaseStats] = field(default_factory=dict)
    burst: dict[str, PhaseStats] = field(default_factory=dict)
    references: dict[str, Reference | None] = field(default_factory=dict)
    reference_problems: dict[str, list[str]] = field(default_factory=dict)
    requests_sent: int = 0
    throttled: bool = False
    stopped_for: str | None = None
    # What was REQUESTED, so a short or partial run is labelled, never read as the gate.
    requested_classes: tuple[str, ...] = ()
    custom_classes: bool = False
    max_requests: int | None = None
    # What actually ran.
    steady_ran: bool = False
    steady_elapsed_s: float = 0.0
    steady_required: tuple[str, ...] = ()
    burst_sent: int = 0
    burst_skipped_for: str | None = None
    harness_error: str | None = None
    server: ServerFigures = field(default_factory=ServerFigures)
    # The catalog size the staging instance serves, as DECLARED by the operator
    # (None: undeclared, so no refusal is exempt and the verdict cannot pass).
    catalog_x: int | None = None
    # Classes whose cold call was the one expected refusal (`is_refused_by_design`).
    refused_by_design: tuple[str, ...] = ()
    # The run window in UTC epoch seconds (wall clock), for counting server events.
    window_start: float | None = None
    window_end: float | None = None

    def gate_rows(self) -> list[GateRow]:
        rows = []
        for phase, stats in (("cold", self.cold), ("steady", self.steady), ("burst", self.burst)):
            for name, s in stats.items():
                if not s.n or name in self.refused_by_design:
                    continue
                rows.append(
                    gate_row(
                        name,
                        self.catalog_x or 0,
                        0.0,
                        phase,
                        s,
                        reference_ok=self.references.get(name) is not None,
                    )
                )
        return rows

    def run_findings(self) -> Findings:
        """Everything this run can decide by itself (the server figures are separate)."""
        plan = self.plan
        invalid: list[str] = []
        if self.throttled:
            invalid.append(
                "the server returned HTTP 429: it throttled the harness, so this measured "
                "the rate limiter, not capacity. Isolate the runner from the anonymous quotas "
                "(PRD section 6) and run again. Nothing was retried."
            )
        if self.harness_error:
            invalid.append(
                f"the harness failed mid-run ({self.harness_error}); nothing after it ran"
            )
        if self.stopped_for and not self.throttled and not self.harness_error:
            invalid.append(f"the run stopped early: {self.stopped_for}")
        if self.requests_sent == 0:
            invalid.append("no request was sent")
        missing = [n for n in self.requested_classes if not (self.cold.get(n) and self.cold[n].n)]
        if missing:
            invalid.append("no cold sample for " + ", ".join(missing))
        if plan.duration_s > 0:
            if not self.steady_ran:
                invalid.append(
                    "the steady-state phase did not run (no class produced a valid reference "
                    "answer to verify against)"
                )
            else:
                if self.steady_elapsed_s < plan.duration_s:
                    invalid.append(
                        f"the steady state ran {self.steady_elapsed_s:,.0f} s of the "
                        f"{plan.duration_s:,.0f} s requested"
                    )
        if plan.burst_requests > 0 and self.burst_sent < plan.burst_requests:
            invalid.append(
                f"{self.burst_sent} of the {plan.burst_requests} burst requests were sent"
                + (f" ({self.burst_skipped_for})" if self.burst_skipped_for else "")
            )

        diagnostic: list[str] = []
        if plan.duration_s < GATE_DURATION_S:
            diagnostic.append(
                f"steady state of {plan.duration_s:g} s requested (the gate: {GATE_DURATION_S:g} s)"
            )
        if plan.concurrency < CONCURRENCY:
            diagnostic.append(f"{plan.concurrency} workers requested (the gate: {CONCURRENCY})")
        if plan.burst_requests <= 0:
            diagnostic.append("no search-heavy burst requested")
        if plan.rate_per_minute is not None:
            diagnostic.append(
                "a paced steady state was requested (the gate is closed-loop at full speed)"
            )
        if self.max_requests is not None:
            diagnostic.append("a hard request cap (--max-requests) was set")
        if self.custom_classes:
            diagnostic.append("a subset of the tool classes was requested")

        # A mix class that drew no steady sample: in a gate-shaped run the
        # measurement is incomplete; in a run already short by request it is what
        # a short sample does (a 4% class can miss ten draws), so it stays diagnostic.
        empty = [n for n in self.steady_required if not (self.steady.get(n) and self.steady[n].n)]
        if self.steady_ran and empty:
            (diagnostic if diagnostic else invalid).append(
                "no steady-state sample for " + ", ".join(empty)
            )

        failed = [
            f"{r.cls}/{r.phase}: " + "; ".join(r.reasons) for r in self.gate_rows() if not r.passed
        ]
        unknown = []
        if self.catalog_x is None:
            unknown.append(
                "the catalog size of the target was not declared (--catalog-size): the gate "
                "needs one run per catalog size, and no refusal can be judged expected"
            )
        if not self.fresh_server_declared:
            unknown.append(
                "the server was not declared freshly restarted (--fresh-server): the cold rows "
                "are first calls, not cold starts"
            )
        return Findings(tuple(invalid), tuple(diagnostic), tuple(failed), tuple(unknown))

    def findings(self) -> Findings:
        return self.run_findings() + server_findings(self.server)

    def verdict(self) -> tuple[str, list[str]]:
        """One of VERDICTS and the reasons (see EXIT_CODES)."""
        f = self.findings()
        return f.status, f.reasons()


async def _post(
    client: httpx.AsyncClient, target: Target, cls: ToolClass, rid: int
) -> Raw | BaseException:
    try:
        resp = await client.post(
            target.mcp_url, content=build_call(cls, rid), headers=request_headers()
        )
        return parse_response(resp.status_code, resp.headers.get("content-type", ""), resp.text)
    except httpx.PoolTimeout:
        return Raw(True, None, "PoolTimeout", transport_error="PoolTimeout")
    except httpx.TimeoutException as exc:
        return Raw(True, None, type(exc).__name__, transport_error=type(exc).__name__)
    except httpx.HTTPError as exc:
        return Raw(True, None, type(exc).__name__, transport_error=type(exc).__name__)


async def run_http(
    client: httpx.AsyncClient,
    target: Target,
    plan: QuotaPlan,
    *,
    classes: Sequence[ToolClass] | None = None,
    fresh_server: bool = False,
    max_requests: int | None = None,
    clock: Callable[[], float] = time.perf_counter,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    query: str = "retention",
    seed: int = 0,
    catalog_x: int | None = None,
    wall: Callable[[], float] = time.time,
) -> HttpReport:
    """Cold samples, then a steady mixed run, then a search burst. Stops at the
    first HTTP 429, at `max_requests` (default: the declared per-day limit) or at a
    harness error; never retries. Every way it stops is recorded for the verdict."""
    report = HttpReport(
        target.base_url, plan, fresh_server, max_requests=max_requests, catalog_x=catalog_x
    )
    report.window_start = wall()
    budget = max_requests if max_requests is not None else plan.limits.per_day
    counter = {"n": 0, "id": 0}
    stop = asyncio.Event()

    def next_id() -> int:
        counter["id"] += 1
        return counter["id"]

    def failed(exc: BaseException) -> None:
        report.harness_error = report.harness_error or type(exc).__name__
        report.stopped_for = report.stopped_for or "harness error"
        stop.set()

    async def one(
        cls: ToolClass, into: dict[str, PhaseStats], *, deadline: float | None = None
    ) -> Outcome | None:
        # The clock is read again immediately before every send (R14).
        if deadline is not None and clock() >= deadline:
            return None
        if stop.is_set() or counter["n"] >= budget:
            if not stop.is_set():
                report.stopped_for = report.stopped_for or "request budget reached"
                stop.set()
            return None
        counter["n"] += 1
        t0 = clock()
        raw = await _post(client, target, cls, next_id())
        outcome = classify(cls, raw, report.references.get(cls.name), (clock() - t0) * 1000)
        if isinstance(raw, Raw) and raw.transport_error == "rate_limited":
            report.throttled = True
            report.stopped_for = "HTTP 429 from the server"
            stop.set()
        into.setdefault(cls.name, PhaseStats()).add(outcome)
        return outcome

    # 1. cold samples: the first call of each class, serially. They are cold
    #    only if the operator restarted the server just before (fresh_server).
    queue = list(classes or tool_classes(rankings=("legacy",), query=query, fetch_url=None))
    derive_fetch = classes is None  # the fetch URL is read from the first query_table answer
    report.custom_classes = classes is not None
    report.requested_classes = tuple(c.name for c in queue) + (
        ("fetch",) if derive_fetch and not any(c.name == "fetch" for c in queue) else ()
    )
    done: list[ToolClass] = []
    i = 0
    try:
        while i < len(queue) and not stop.is_set() and counter["n"] < budget:
            cls = queue[i]
            i += 1
            counter["n"] += 1
            started = clock()
            raw = await _post(client, target, cls, next_id())
            ms = (clock() - started) * 1000
            # The shared rule of both runners (capacity.is_refused_by_design).
            by_design = is_refused_by_design(cls, raw, catalog_x)
            if by_design:
                ref, problems = None, []
            elif not isinstance(raw, Raw) or raw.transport_error:
                ref, problems = None, ["transport failure"]
            elif raw.is_error:
                ref, problems = None, [f"the reference call was refused ({error_code(raw.text)})"]
            elif expected_refusal(cls, catalog_x) is not None:
                ref, problems = None, ["expected the over-cap scope refusal, got an answer"]
            else:
                ref, problems = make_reference(cls, raw)
            report.references[cls.name] = ref
            report.reference_problems[cls.name] = problems
            outcome = (
                Outcome("refused", "by_design", latency_ms=ms)
                if by_design
                else classify(cls, raw, ref, ms)
            )
            report.cold.setdefault(cls.name, PhaseStats()).add(outcome)
            if by_design:
                report.refused_by_design += (cls.name,)
            done.append(cls)
            if isinstance(raw, Raw) and raw.transport_error == "rate_limited":
                report.throttled = True
                report.stopped_for = "HTTP 429 from the server"
                stop.set()
            elif derive_fetch and cls.name == "query_table" and ref is not None:
                url = _first_url(raw, cls)
                if url:
                    queue.extend(
                        c for c in tool_classes(rankings=(), fetch_url=url) if c.name == "fetch"
                    )
    except Exception as exc:  # noqa: BLE001 — reported as INVALID, never as a verdict
        failed(exc)
    if counter["n"] >= budget and i < len(queue):
        report.stopped_for = report.stopped_for or "request budget reached"
        stop.set()

    # 2. steady state: `concurrency` closed-loop workers over a weighted mix drawn
    #    from one seeded, unbounded stream (any duration, the same mix, O(1) memory).
    runnable = [c for c in done if report.references.get(c.name) is not None]
    mix = mixed_stream(runnable, seed)
    report.steady_required = tuple(c.name for c in _mix_classes(runnable))
    if report.steady_required and plan.duration_s > 0 and not stop.is_set():
        started = clock()
        end = started + plan.duration_s
        pacer = Pacer(
            plan.rate_per_minute,
            clock=clock,
            sleep=sleep,
            deadline=end,
            budget=plan.steady_requests,
        )
        report.steady_ran = True

        async def worker() -> None:
            try:
                while not stop.is_set() and await pacer.wait(stop):
                    await one(next(mix), report.steady, deadline=end)
            except Exception as exc:  # noqa: BLE001 — reported as INVALID
                failed(exc)

        await asyncio.gather(*(worker() for _ in range(plan.concurrency)))
        # A paced run can spend its slots before the window ends: the phase
        # still lasts the window (interrupted by a stop), it just sends nothing.
        await sleep_unless_stopped(end - clock(), stop, sleep)
        report.steady_elapsed_s = clock() - started

    # 3. burst: search-heavy, all at once, reported on its own.
    searches = [c for c in runnable if c.kind == "search"]
    if plan.burst_requests and stop.is_set():
        report.burst_skipped_for = f"skipped: the run had stopped ({report.stopped_for})"
    elif plan.burst_requests and not searches:
        report.burst_skipped_for = "skipped: no search class had a valid reference"
    if searches and plan.burst_requests and not stop.is_set():
        burst_calls = [searches[i % len(searches)] for i in range(plan.burst_requests)]
        results = await asyncio.gather(
            *(one(c, report.burst) for c in burst_calls), return_exceptions=True
        )
        for res in results:
            if isinstance(res, Exception):
                failed(res)
        report.burst_sent = sum(s.n for s in report.burst.values())
        if report.burst_sent < plan.burst_requests and report.stopped_for:
            report.burst_skipped_for = f"cut short: the run stopped ({report.stopped_for})"

    report.requests_sent = counter["n"]
    report.window_end = wall()
    return report


def _mix_classes(runnable: Sequence[ToolClass]) -> list[ToolClass]:
    """The classes the steady-state mix draws from (each must get samples)."""
    by_base, names = _mix_members(runnable)
    return [by_base[n] for n in names]


def _first_url(raw: Raw, cls: ToolClass) -> str | None:
    decl = config.CATALOG.table(cls.args.get("database", ""), cls.args.get("table", ""))
    rows = (raw.data or {}).get("data") or []
    if decl is None or decl.url_column is None or not rows:
        return None
    value = rows[0].get(decl.url_column)
    return value if isinstance(value, str) and value else None


VERDICT_MEANING = {
    "PASS": "PASS: the gate run is complete and every criterion is known and passes "
    "(for this catalog size; the gate needs one run per catalog size)",
    "FAIL": "FAIL: a measured criterion fails the gate",
    "INVALID": "INVALID: this run is not a capacity measurement; it says nothing about the gate",
    "DIAGNOSTIC": "DIAGNOSTIC ONLY, NOT THE GATE: the run did what was asked, which is less "
    "than the gate",
    "NOT_ESTABLISHED": "NOT ESTABLISHED: every measured criterion passes, but at least one is "
    "unknown; the gate is not passed",
}


def render_http_markdown(report: HttpReport) -> str:
    status, reasons = report.verdict()
    plan = report.plan
    lines = [
        "**LIVE-TRANSPORT RUN against a staging host. Numbers are only as good as the staging "
        "instance and the isolation of this runner from the anonymous quotas.**",
        "",
        f"- target {report.target}; {report.requests_sent:,} requests sent; "
        f"stopped for: {report.stopped_for or 'nothing (ran as requested)'}",
        "- catalog size of the target (declared): "
        + ("NOT DECLARED" if report.catalog_x is None else f"x{report.catalog_x}")
        + (
            "; refused by design (the over-cap scope literal): "
            + ", ".join(report.refused_by_design)
            if report.refused_by_design
            else ""
        ),
        f"- requested: cold samples of {len(report.requested_classes)} classes, "
        f"{plan.concurrency} workers for {plan.duration_s:g} s"
        + (f" paced at {plan.rate_per_minute:g}/min" if plan.rate_per_minute is not None else "")
        + f", a burst of {plan.burst_requests}"
        + (
            f", capped at {report.max_requests} requests" if report.max_requests is not None else ""
        ),
        f"- ran: steady state {report.steady_elapsed_s:,.0f} s"
        + ("" if report.steady_ran else " (did not run)")
        + f", burst {report.burst_sent} of {plan.burst_requests}",
        f"- gate: p50 < {GATE_P50_MS:.0f} ms, p95 < {GATE_P95_MS:.0f} ms, >= "
        f"{GATE_COMPLETE_RATE:.1%} complete and correct per class, zero pool timeouts "
        f"(client and server), server RSS < {GATE_RSS_MB:.0f} MB",
        "- cold rows are cold only if the server was restarted just before the run"
        + (
            " (declared)"
            if report.fresh_server_declared
            else " (NOT declared: treat as first-call)"
        ),
        "- server-side figures (operator-supplied): upstream pool timeouts "
        + ("unknown" if report.server.pool_timeouts is None else f"{report.server.pool_timeouts}")
        + ", peak RSS "
        + (
            "unknown"
            if report.server.peak_rss_mb is None
            else f"{report.server.peak_rss_mb:.0f} MB"
        ),
        "",
        "| class | phase | n | complete | incorrect | partial | refused | errored | p50 / p95 / max ms | client pool timeouts | verdict |",  # noqa: E501
        "|---|---|---:|---:|---:|---:|---:|---|---|---:|---|",
    ]
    rows = {(r.cls, r.phase): r for r in report.gate_rows()}
    for phase, stats in (("cold", report.cold), ("steady", report.steady), ("burst", report.burst)):
        for name, s in stats.items():
            g = rows.get((name, phase))
            errs = ", ".join(f"{k}:{v}" for k, v in sorted(s.errored.items())) or "0"
            mark = (
                "refused by design"
                if name in report.refused_by_design
                else ("PASS" if g and g.passed else "FAIL")
            )
            lines.append(
                f"| {name} | {phase} | {s.n} | {s.complete} | {s.incorrect} | {s.partial} | "
                f"{s.refused} | {errs} | {s.p50_ms:.0f} / {s.p95_ms:.0f} / {s.max_ms:.0f} | "
                f"{s.pool_timeouts} | {mark} |"
            )
    lines += ["", f"## Verdict: {status}", f"- {VERDICT_MEANING[status]}"]
    lines += [f"- {r}" for r in reasons]
    return "\n".join(lines)


def default_concurrency() -> int:
    return CONCURRENCY
