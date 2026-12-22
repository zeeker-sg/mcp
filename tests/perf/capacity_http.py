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
  limiter, not capacity).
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
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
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
    classify,
    gate_row,
    make_reference,
    mixed_sequence,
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
        if self.steady_per_minute > self.limits.per_minute:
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


class Pacer:
    """Spaces calls at a fixed rate across all workers (never faster)."""

    def __init__(
        self,
        per_minute: float | None,
        *,
        clock: Callable[[], float] = time.perf_counter,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._gap = 60.0 / per_minute if per_minute else 0.0
        self._clock, self._sleep = clock, sleep
        self._next = 0.0

    async def wait(self) -> None:
        if not self._gap:
            return
        now = self._clock()
        slot = max(self._next, now)
        self._next = slot + self._gap
        if slot > now:
            await self._sleep(slot - now)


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
    server_rss_kb: list[int] = field(default_factory=list)

    def gate_rows(self) -> list[GateRow]:
        rows = []
        for phase, stats in (("cold", self.cold), ("steady", self.steady), ("burst", self.burst)):
            for name, s in stats.items():
                if not s.n:
                    continue
                rows.append(
                    gate_row(
                        name,
                        1,
                        0.0,
                        phase,
                        s,
                        reference_ok=self.references.get(name) is not None,
                    )
                )
        return rows

    def verdict(self) -> tuple[str, list[str]]:
        """PASS, FAIL or INVALID (the run itself was not a capacity measurement)."""
        if self.throttled:
            return "INVALID", [
                "the server returned HTTP 429: it throttled the harness, so this measured "
                "the rate limiter, not capacity. Isolate the runner from the anonymous quotas "
                "(PRD section 6) and run again. Nothing was retried."
            ]
        reasons = [
            f"{r.cls}/{r.phase}: " + "; ".join(r.reasons) for r in self.gate_rows() if not r.passed
        ]
        if self.server_rss_kb and max(self.server_rss_kb) / 1024 >= GATE_RSS_MB:
            reasons.append(
                f"server RSS {max(self.server_rss_kb) / 1024:.0f} MB >= {GATE_RSS_MB:.0f}"
            )
        return ("FAIL" if reasons else "PASS"), reasons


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
    rss_probe: Callable[[], Awaitable[int | None]] | None = None,
    rss_interval_s: float = 60.0,
    query: str = "retention",
) -> HttpReport:
    """Cold samples, then a steady mixed run, then a search burst. Stops at the
    first HTTP 429 or at `max_requests`; never retries."""
    report = HttpReport(target.base_url, plan, fresh_server)
    budget = max_requests if max_requests is not None else plan.limits.per_day
    counter = {"n": 0, "id": 0}
    stop = asyncio.Event()

    def next_id() -> int:
        counter["id"] += 1
        return counter["id"]

    async def one(cls: ToolClass, into: dict[str, PhaseStats]) -> Outcome | None:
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
    done: list[ToolClass] = []
    i = 0
    while i < len(queue) and not stop.is_set() and counter["n"] < budget:
        cls = queue[i]
        i += 1
        counter["n"] += 1
        started = clock()
        raw = await _post(client, target, cls, next_id())
        ms = (clock() - started) * 1000
        ref, problems = (
            make_reference(cls, raw)
            if isinstance(raw, Raw) and not raw.transport_error
            else (None, ["transport failure"])
        )
        report.references[cls.name] = ref
        report.reference_problems[cls.name] = problems
        report.cold.setdefault(cls.name, PhaseStats()).add(classify(cls, raw, ref, ms))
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
    if counter["n"] >= budget and i < len(queue):
        report.stopped_for = report.stopped_for or "request budget reached"
        stop.set()
    classes_run = done

    # 2. steady state: `concurrency` closed-loop workers over a weighted mix.
    runnable = [c for c in classes_run if report.references.get(c.name) is not None]
    if runnable and not stop.is_set():
        pacer = Pacer(plan.rate_per_minute, clock=clock, sleep=sleep)
        end = clock() + plan.duration_s
        seq = mixed_sequence(runnable, 100_000)
        cursor = iter(seq)

        async def worker() -> None:
            while clock() < end and not stop.is_set():
                await pacer.wait()
                cls = next(cursor)
                await one(cls, report.steady)

        async def rss_loop() -> None:
            while clock() < end and not stop.is_set():
                kb = await rss_probe() if rss_probe else None
                if kb is not None:
                    report.server_rss_kb.append(kb)
                await sleep(rss_interval_s)

        tasks = [asyncio.ensure_future(worker()) for _ in range(plan.concurrency)]
        if rss_probe is not None:
            tasks.append(asyncio.ensure_future(rss_loop()))
        try:
            await asyncio.gather(*tasks[: plan.concurrency])
        finally:
            for t in tasks[plan.concurrency :]:
                t.cancel()
            await asyncio.gather(*tasks[plan.concurrency :], return_exceptions=True)

    # 3. burst: search-heavy, all at once, reported on its own.
    searches = [c for c in runnable if c.kind == "search"]
    if searches and plan.burst_requests and not stop.is_set():
        burst_calls = [searches[i % len(searches)] for i in range(plan.burst_requests)]
        await asyncio.gather(*(one(c, report.burst) for c in burst_calls))

    report.requests_sent = counter["n"]
    return report


def _first_url(raw: Raw, cls: ToolClass) -> str | None:
    decl = config.CATALOG.table(cls.args.get("database", ""), cls.args.get("table", ""))
    rows = (raw.data or {}).get("data") or []
    if decl is None or decl.url_column is None or not rows:
        return None
    value = rows[0].get(decl.url_column)
    return value if isinstance(value, str) and value else None


def render_http_markdown(report: HttpReport) -> str:
    status, reasons = report.verdict()
    lines = [
        "**LIVE-TRANSPORT RUN against a staging host. Numbers are only as good as the staging "
        "instance and the isolation of this runner from the anonymous quotas.**",
        "",
        f"- target {report.target}; {report.requests_sent:,} requests sent; "
        f"stopped for: {report.stopped_for or 'duration elapsed'}",
        f"- gate: p50 < {GATE_P50_MS:.0f} ms, p95 < {GATE_P95_MS:.0f} ms, >= "
        f"{GATE_COMPLETE_RATE:.1%} complete and correct per class, zero pool timeouts",
        "- cold rows are cold only if the server was restarted just before the run"
        + (
            " (declared)"
            if report.fresh_server_declared
            else " (NOT declared: treat as first-call)"
        ),
        "",
        "| class | phase | n | complete | incorrect | partial | refused | errored | p50 / p95 / max ms | pool timeouts | verdict |",  # noqa: E501
        "|---|---|---:|---:|---:|---:|---:|---|---|---:|---|",
    ]
    rows = {(r.cls, r.phase): r for r in report.gate_rows()}
    for phase, stats in (("cold", report.cold), ("steady", report.steady), ("burst", report.burst)):
        for name, s in stats.items():
            g = rows.get((name, phase))
            errs = ", ".join(f"{k}:{v}" for k, v in sorted(s.errored.items())) or "0"
            lines.append(
                f"| {name} | {phase} | {s.n} | {s.complete} | {s.incorrect} | {s.partial} | "
                f"{s.refused} | {errs} | {s.p50_ms:.0f} / {s.p95_ms:.0f} / {s.max_ms:.0f} | "
                f"{s.pool_timeouts} | {'PASS' if g and g.passed else 'FAIL'} |"
            )
    if report.server_rss_kb:
        lines += [
            "",
            f"- server RSS (via /admin/metrics): min {min(report.server_rss_kb) / 1024:.0f} MB, "
            f"max {max(report.server_rss_kb) / 1024:.0f} MB over {len(report.server_rss_kb)} samples",  # noqa: E501
        ]
    lines += ["", f"## Verdict: {status}"] + [f"- {r}" for r in reasons]
    return "\n".join(lines)


def default_concurrency() -> int:
    return CONCURRENCY
