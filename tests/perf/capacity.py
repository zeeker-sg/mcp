"""Capacity evidence for the real tools (PERF-1 / PRD §6 "Capacity" gate).

Library behind `scripts/perf/load_report.py` and `tests/test_load_report.py`.

What it does: drives the REAL tool stack (in-memory MCP client, full middleware
chain, real caches, real upstream limiter and search admission) against the
offline catalog upstream, one tool class at a time and as a mixed workload,
at a configurable concurrency and per-request upstream latency, on the reviewed
catalog and on a catalog grown to 10x with unrelated synthetic collections.

OFFLINE MOCK EVIDENCE. The upstream is an in-process `httpx.MockTransport`
with a fixed sleep per request. Nothing here says anything about production
latency percentiles, real memory, real connection-pool behaviour or proxy
behaviour. See evidence/next/capacity-offline.md for what it does not show.

"Complete and correct" is VERIFIED, never assumed: every successful response
is checked against an expectation built from an idle, serial run of the same
call (row identity and count), plus fixture-independent invariants (a citation
on every row, no coverage gap, the requested row for `fetch`). A fast empty
or wrong answer is counted `incorrect`, so fast failure cannot satisfy the
latency target.

Everything is clock-injectable: under `tests/perf/virtual_clock.py` a run is
exactly reproducible and CPU time does not count.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import random
import re
import resource
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from mcp_zeeker import config
from mcp_zeeker.core.search_plan import (
    ScopeProblem,
    ScopeRejected,
    UnknownDatabase,
    build_search_plan,
)
from mcp_zeeker.core.visibility import _INVALID_SCOPE_MESSAGES
from tests.perf.catalog_upstream import (
    CatalogUpstream,
    add_synthetic_tables,
    catalog_env,
    synthetic_catalog,
)

# -- the gate (PRD §6 Capacity) -------------------------------------------------

GATE_P50_MS = 300.0
GATE_P95_MS = 1500.0
GATE_COMPLETE_RATE = 0.995
GATE_RSS_MB = 256.0
CONCURRENCY = 50

# Fixed literals emitted by search admission / the fan-out deadline; an error
# with one of these texts is a deliberate, early refusal (never a partial answer).
REFUSAL_TEXTS = (
    "upstream_unavailable: search capacity is busy; retry later",
    "upstream_unavailable: search did not finish in time; retry later",
)

DEFAULT_QUERY = "retention"


# -- statistics -----------------------------------------------------------------


def percentile(values: Sequence[float], q: float) -> float:
    """Nearest-rank percentile: the smallest value with at least q of the
    sample at or below it. p95 of 1..100 is 95; an empty sample is 0."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(q * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def rss_now_kb() -> int | None:
    """Current resident set of THIS process in KiB, stdlib only (None if unknown)."""
    try:
        with open(f"/proc/{os.getpid()}/statm") as f:
            return int(f.read().split()[1]) * (os.sysconf("SC_PAGE_SIZE") // 1024)
    except (OSError, ValueError, IndexError):
        pass
    try:
        out = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(os.getpid())],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
        return int(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def rss_peak_kb() -> int:
    """Peak resident set of this process so far in KiB (monotonic)."""
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak // 1024 if sys.platform == "darwin" else peak  # bytes on macOS, KiB on Linux


# -- responses and outcomes -----------------------------------------------------


@dataclass
class Raw:
    """A tool result, from the in-memory client or from HTTP, in one shape."""

    is_error: bool
    data: dict | None  # structured content on success
    text: str = ""  # the first text block (the error message on failure)
    transport_error: str | None = None  # "PoolTimeout", "ReadTimeout", ... (HTTP only)


def raw_from_result(result: Any) -> Raw:
    text = ""
    if getattr(result, "content", None):
        text = getattr(result.content[0], "text", "") or ""
    return Raw(bool(result.is_error), result.structured_content, text)


_CODE = re.compile(r"^(?:Error calling tool '[^']*': )?([a-z_]+): ")


def error_code(text: str) -> str:
    m = _CODE.match(text)
    return m.group(1) if m else "uncatalogued"


@dataclass(frozen=True)
class Outcome:
    kind: str  # complete | incorrect | partial | refused | errored | cancelled
    code: str = ""  # error code for errored / transport error name
    problems: tuple[str, ...] = ()
    latency_ms: float = 0.0


# -- tool classes ---------------------------------------------------------------


@dataclass(frozen=True)
class ToolClass:
    name: str
    tool: str
    args: dict
    kind: str  # directory | table | search
    ranking: str | None = None  # search only: legacy | bm25_rrf
    note: str = ""

    @property
    def label(self) -> str:
        return self.name


FIXTURE_DB = "pdpc"
FIXTURE_TABLE = "enforcement_decisions"
FIXTURE_COLLECTION = "judgments"
FIXTURE_FETCH_URL = f"https://example.test/{FIXTURE_DB}/{FIXTURE_TABLE}/0"
RANKING_LABEL = {"legacy": "legacy", "bm25": "bm25", "bm25_rrf": "ranked"}


def searchable_collections(catalog=None, limit: int = 9) -> list[str]:
    """IDs of the collections that can be searched (at most the 9 a request may name)."""
    catalog = catalog or config.CATALOG
    ids = []
    for coll in catalog.collections:
        for t in coll.tables:
            decl = catalog.table(coll.database, t)
            if decl is not None and decl.record_search is not None:
                ids.append(coll.id)
                break
    return ids[:limit]


def tool_classes(
    *,
    rankings: Sequence[str] = ("legacy", "bm25_rrf"),
    query: str = DEFAULT_QUERY,
    fetch_url: str | None = FIXTURE_FETCH_URL,
    database: str = FIXTURE_DB,
    table: str = FIXTURE_TABLE,
    collection: str = FIXTURE_COLLECTION,
    directory_views: Sequence[str] = (),
) -> list[ToolClass]:
    """Every non-fragment tool class, measured separately.

    `directory_views` names extra `list_databases(view=...)` classes; the
    argument does not exist on every base, so the caller adds it only when
    the tool schema has it (see `schema_supports`).
    """
    out = [ToolClass("list_databases", "list_databases", {}, "directory")]
    out += [
        ToolClass(
            f"list_databases[{v}]", "list_databases", {"view": v}, "directory", note="directory"
        )
        for v in directory_views
    ]
    out += [
        ToolClass("list_tables", "list_tables", {"database": database}, "directory"),
        ToolClass(
            "describe_table", "describe_table", {"database": database, "table": table}, "table"
        ),
        ToolClass(
            "query_table",
            "query_table",
            {"database": database, "table": table, "limit": 5},
            "table",
        ),
    ]
    if fetch_url:
        out.append(
            ToolClass(
                "fetch",
                "fetch",
                {"database": database, "table": table, "url": fetch_url},
                "table",
            )
        )
    scopes = (
        ("search_default", {"query": query}),
        ("search_collection", {"query": query, "collections": [collection]}),
        # every approved searchable collection at once (the widest `collections` scope)
        ("search_widest", {"query": query, "collections": searchable_collections()}),
        # every database: the legacy broad scope; at 10x the plan cap refuses it by design
        ("search_all_databases", {"query": query, "databases": list(config.ALLOWED_DATABASES)}),
    )
    for ranking in rankings:
        for name, args in scopes:
            out.append(
                ToolClass(
                    f"{name}@{RANKING_LABEL[ranking]}",
                    "search",
                    dict(args),
                    "search",
                    ranking=ranking,
                )
            )
    return out


# Mixed workload: what an agent session looks like (share of calls).
MIXED_WEIGHTS = {
    "search_default": 0.25,
    "search_collection": 0.15,
    "query_table": 0.20,
    "fetch": 0.12,
    "list_tables": 0.10,
    "describe_table": 0.08,
    "list_databases": 0.06,
    "search_widest": 0.04,
}
# Searches the plan cap refuses by design once the catalog is grown (the
# unrelated tables live in databases such a scope names).
SCOPE_CAPPED_AT_GROWTH = "search_all_databases"
# The one refusal that is "by design": the server's fixed over-cap scope literal
# (SRCH-1, `core/visibility.py`), read from the server, never copied.
SCOPE_TOO_BROAD_TEXT = _INVALID_SCOPE_MESSAGES[ScopeProblem.TOO_BROAD]
# The reviewed (1x) catalog, captured at import: the base every "x N" size is
# grown from. Read here, not from `config.CATALOG` at call time, which a sized
# environment has already replaced with the grown catalog.
REVIEWED_CATALOG = config.CATALOG


def plan_exceeds_cap(cls: ToolClass, multiplier: int, *, base: Any = None) -> bool:
    """Whether the server's own planner rejects `cls`'s scope as too broad on
    `base` (default: the reviewed catalog) grown to `multiplier`, the same build
    the in-process and the HTTP fixtures serve. Only a real over-cap plan makes
    a refusal expected."""
    if cls.kind != "search":
        return False
    grown, _ = grow_catalog(base if base is not None else REVIEWED_CATALOG, multiplier)
    values: dict[str, Any] = {"SEARCH_RANKING": cls.ranking} if cls.ranking else {}
    with patched_config(**values):
        passages = config.passage_search_enabled()
    try:
        build_search_plan(
            grown,
            databases=cls.args.get("databases"),
            collections=cls.args.get("collections"),
            allowed_databases=config.ALLOWED_DATABASES,
            passages=passages,
            max_targets=config.SEARCH_MAX_PLAN_TARGETS,
            denylist=config.SEARCH_DENYLIST_PATTERNS,
        )
    except ScopeRejected as exc:
        return exc.problem is ScopeProblem.TOO_BROAD
    except UnknownDatabase:
        return False
    return False


def expected_refusal(cls: ToolClass, catalog_x: int | None, *, base: Any = None) -> str | None:
    """The one refusal text that is by design for `cls` at catalog size
    `catalog_x`, or None (then EVERY refusal of `cls` is a failure).

    Only the all-databases search, only on a grown catalog (> 1x) where the
    planner really exceeds the cap, and only with the over-cap scope literal.
    An undeclared size (None) exempts nothing."""
    if (
        catalog_x is None
        or catalog_x <= 1
        or cls.kind != "search"
        or cls.name.split("@")[0] != SCOPE_CAPPED_AT_GROWTH
        or not plan_exceeds_cap(cls, catalog_x, base=base)
    ):
        return None
    return SCOPE_TOO_BROAD_TEXT


_TOOL_ERROR_PREFIX = re.compile(r"^Error calling tool '[^']*': ")
# Over HTTP the server's error middleware appends the request's correlation ID.
_REQUEST_ID_SUFFIX = re.compile(r" \[request_id: [0-9a-f]+\]$")


def error_literal(text: str) -> str:
    """The server's fixed error literal inside a tool-error text: without the
    in-memory client's prefix or the HTTP transport's request-ID suffix."""
    return _REQUEST_ID_SUFFIX.sub("", _TOOL_ERROR_PREFIX.sub("", text, count=1), count=1)


def is_refused_by_design(
    cls: ToolClass, raw: Raw | BaseException, catalog_x: int | None, *, base: Any = None
) -> bool:
    """THE shared scope-rejection rule of both capacity runners (in-process
    and HTTP): a response counts as "refused by design" only when it is the
    one expected refusal for this class at this catalog size, with exactly the
    expected text. Any other refusal (a blank query's `invalid_query`, any
    error at 1x, another scope literal, a capacity refusal, a transport error)
    is not exempt and is measured, so it fails its class."""
    expected = expected_refusal(cls, catalog_x, base=base)
    if expected is None or not isinstance(raw, Raw) or raw.transport_error or not raw.is_error:
        return False
    return error_literal(raw.text) == expected


def _mix_members(classes: Sequence[ToolClass]) -> tuple[dict[str, ToolClass], list[str]]:
    ranking = next((c.ranking for c in classes if c.ranking), None)
    by_base: dict[str, ToolClass] = {}
    for c in classes:
        base = c.name.split("@")[0]
        if base in MIXED_WEIGHTS and (c.ranking in (None, ranking)):
            by_base[base] = c
    return by_base, sorted(by_base)


def mixed_sequence(classes: Sequence[ToolClass], n: int, seed: int = 0) -> list[ToolClass]:
    """A deterministic weighted draw of `n` calls (same seed, same sequence)."""
    by_base, names = _mix_members(classes)
    weights = [MIXED_WEIGHTS[b] for b in names]
    rng = random.Random(seed)
    return [by_base[b] for b in rng.choices(names, weights=weights, k=n)]


def mixed_stream(classes: Sequence[ToolClass], seed: int = 0) -> Iterator[ToolClass]:
    """The same weighted draw as `mixed_sequence`, without end and without a
    list: one call at a time from one seeded generator, so a soak of any
    length keeps the documented mix and holds O(1) memory. Its first `n`
    draws ARE `mixed_sequence(classes, n, seed)` (one `random()` per draw)."""
    by_base, names = _mix_members(classes)
    if not names:
        return
    weights = [MIXED_WEIGHTS[b] for b in names]
    rng = random.Random(seed)
    while True:
        (name,) = rng.choices(names, weights=weights, k=1)
        yield by_base[name]


def schema_supports(tool_schemas: dict[str, dict], tool: str, argument: str) -> bool:
    props = (tool_schemas.get(tool) or {}).get("properties") or {}
    return argument in props


# -- verification ---------------------------------------------------------------


@dataclass(frozen=True)
class Reference:
    """What a correct answer looks like: taken from an idle serial call."""

    count: int
    identity: frozenset


def _rows(raw: Raw) -> list[dict]:
    rows = (raw.data or {}).get("data")
    return rows if isinstance(rows, list) else []


def _url_column(args: dict) -> str | None:
    decl = config.CATALOG.table(args.get("database", ""), args.get("table", ""))
    return decl.url_column if decl is not None else None


def identity(cls: ToolClass, raw: Raw) -> frozenset:
    rows = _rows(raw)
    if cls.tool == "list_databases":
        return frozenset((r.get("name"), r.get("table_count")) for r in rows)
    if cls.tool == "list_tables":
        return frozenset(r.get("name") for r in rows)
    if cls.tool == "describe_table":
        return frozenset(
            (r.get("name"), tuple(c.get("name") for c in r.get("columns", []))) for r in rows
        )
    if cls.tool in ("query_table", "fetch"):
        col = _url_column(cls.args)
        return frozenset(r.get(col) for r in rows)
    # A multiset of evidence keys: two distinct records may share database,
    # table AND url (R15), so a set of (database, table, url) would hide one.
    return frozenset(Counter(_evidence_key(r) for r in rows).items())


# Fields that rank a hit but do not make it a different hit.
SCORE_FIELDS = frozenset({"_score", "_fused_score"})
# Fields that differ between two calls for the same hit (the per-call
# retrieval time inside the citation); compared within one response, never
# across responses.
_PER_CALL_FIELDS = ("_citation",)


def hit_key(row: dict) -> str:
    """The search contract's identity of one hit, inside one response: every
    caller-visible field except the score. Two rows are the same hit only when
    this is equal (canonical JSON: rows hold unhashable values)."""
    return json.dumps(
        {k: v for k, v in row.items() if k not in SCORE_FIELDS}, sort_keys=True, default=str
    )


def _evidence_key(row: dict) -> str:
    """`hit_key` minus what changes per call: comparable ACROSS responses."""
    return json.dumps(
        {k: v for k, v in row.items() if k not in SCORE_FIELDS and k not in _PER_CALL_FIELDS},
        sort_keys=True,
        default=str,
    )


def coverage_gap(raw: Raw) -> str | None:
    """Why a successful search response is not complete, or None."""
    pagination = (raw.data or {}).get("pagination") or {}
    if pagination.get("failed_tables"):
        return "failed_tables"
    coverage = pagination.get("coverage")
    if coverage:
        if coverage.get("query_status") != "complete":
            return "coverage_incomplete"
        if any(t.get("status") != "completed" for t in coverage.get("targets", [])):
            return "coverage_target"
    return None


def invariants(cls: ToolClass, raw: Raw) -> list[str]:
    """Checks that need no reference: the shape of a usable, citable answer."""
    if raw.is_error or not isinstance(raw.data, dict):
        return ["not a successful structured response"]
    rows = _rows(raw)
    problems: list[str] = []
    if not rows:
        return ["empty result"]
    if cls.tool == "list_databases":
        names = [r.get("name") for r in rows]
        if names != list(config.ALLOWED_DATABASES):
            problems.append("database list differs from the allowlist")
        if any(not r.get("license") for r in rows):
            problems.append("a database row without a license")
    elif cls.tool == "list_tables":
        if any(not r.get("name") for r in rows):
            problems.append("a table row without a name")
    elif cls.tool == "describe_table":
        row = rows[0]
        names = [c.get("name") for c in row.get("columns", [])]
        if len(rows) != 1 or row.get("name") != cls.args["table"] or not names:
            problems.append("describe_table did not describe the requested table")
        elif set(row.get("light_columns", [])) - set(row.get("available_columns", [])):
            problems.append("light columns outside the available columns")
    elif cls.tool in ("query_table", "fetch", "search"):
        if any(not r.get("_citation") for r in rows):
            problems.append("a row without a citation")
        if cls.tool == "search":
            if any(not r.get("url") for r in rows):
                problems.append("a search row without a url")
            # Distinct evidence may share a URL (a judgment, its case summary
            # and an issue; two records of one table): a duplicate is the same
            # hit in every caller-visible field but the score.
            keys = [hit_key(r) for r in rows]
            if len(set(keys)) != len(keys):
                problems.append("duplicate search rows")
            if len(rows) > cls.args.get("limit", 20):
                problems.append("more rows than the limit")
        else:
            col = _url_column(cls.args)
            if col is None or any(not r.get(col) for r in rows):
                problems.append("a row without its url")
            if cls.tool == "fetch" and (len(rows) != 1 or rows[0].get(col) != cls.args.get("url")):
                problems.append("fetch did not return the requested row")
    if cls.tool == "search":
        gap = coverage_gap(raw)
        if gap:
            problems.append(f"coverage gap ({gap})")
    return problems


def make_reference(cls: ToolClass, raw: Raw) -> tuple[Reference | None, list[str]]:
    problems = invariants(cls, raw)
    if problems:
        return None, problems
    return Reference(len(_rows(raw)), identity(cls, raw)), []


def check(cls: ToolClass, raw: Raw, ref: Reference | None) -> list[str]:
    """Everything wrong with a successful response (empty list = correct)."""
    problems = invariants(cls, raw)
    if problems or ref is None:
        return problems
    if len(_rows(raw)) != ref.count:
        problems.append(f"row count {len(_rows(raw))} != expected {ref.count}")
    if identity(cls, raw) != ref.identity:
        problems.append("row identity differs from the expected rows")
    return problems


def classify(cls: ToolClass, raw: Raw | BaseException, ref: Reference | None, ms: float) -> Outcome:
    if isinstance(raw, asyncio.CancelledError):
        return Outcome("cancelled", latency_ms=ms)
    if isinstance(raw, BaseException):
        return Outcome("errored", type(raw).__name__, latency_ms=ms)
    if raw.transport_error:
        return Outcome("errored", raw.transport_error, latency_ms=ms)
    if raw.is_error:
        if error_literal(raw.text) in REFUSAL_TEXTS:
            return Outcome("refused", "upstream_unavailable", latency_ms=ms)
        return Outcome("errored", error_code(raw.text), latency_ms=ms)
    if cls.kind == "search" and coverage_gap(raw):
        return Outcome("partial", latency_ms=ms)
    problems = check(cls, raw, ref)
    if problems:
        return Outcome("incorrect", problems=tuple(problems), latency_ms=ms)
    return Outcome("complete", latency_ms=ms)


# -- per-phase statistics -------------------------------------------------------


@dataclass
class PhaseStats:
    """Everything measured for one class in one phase (cold or warm)."""

    n: int = 0
    complete: int = 0
    incorrect: int = 0
    partial: int = 0
    refused: int = 0
    cancelled: int = 0
    errored: dict[str, int] = field(default_factory=dict)
    lat_ms: list[float] = field(default_factory=list, repr=False)
    upstream_requests: int = 0
    peak_in_flight: int = 0
    peak_queued_sampled: int = 0
    peak_admission_waiting_sampled: int = 0
    pool_timeouts: int = 0  # seen by the load generator's own HTTP client (--target-url)
    # Seen by the SERVER's upstream client, before exception translation
    # (`LimitedAsyncClient.pool_timeouts`): known in-process, where the harness
    # can read the server's counter; supplied by the operator for --target-url.
    server_pool_timeouts: int = 0
    upstream_cancelled: int = 0  # upstream requests cancelled mid-flight (cancel probe)
    drained: bool = True
    first_problems: list[str] = field(default_factory=list)

    def add(self, o: Outcome) -> None:
        self.n += 1
        if o.kind == "errored":
            self.errored[o.code] = self.errored.get(o.code, 0) + 1
            if "pool" in o.code.lower():
                self.pool_timeouts += 1
        elif o.kind in ("complete", "incorrect", "partial", "refused", "cancelled"):
            setattr(self, o.kind, getattr(self, o.kind) + 1)
        if o.kind != "cancelled":
            self.lat_ms.append(o.latency_ms)
        if o.problems and len(self.first_problems) < 3:
            self.first_problems.append(o.problems[0])

    @property
    def n_errored(self) -> int:
        return sum(self.errored.values())

    @property
    def counted(self) -> int:
        """Calls that ran to an answer (cancelled calls are reported separately)."""
        return self.n - self.cancelled

    @property
    def complete_rate(self) -> float:
        return self.complete / self.counted if self.counted else 0.0

    @property
    def p50_ms(self) -> float:
        return percentile(self.lat_ms, 0.50)

    @property
    def p95_ms(self) -> float:
        return percentile(self.lat_ms, 0.95)

    @property
    def max_ms(self) -> float:
        return max(self.lat_ms, default=0.0)

    def to_dict(self) -> dict:
        d = {k: v for k, v in asdict(self).items() if k != "lat_ms"}
        d.update(
            p50_ms=round(self.p50_ms, 1),
            p95_ms=round(self.p95_ms, 1),
            max_ms=round(self.max_ms, 1),
            complete_rate=round(self.complete_rate, 4),
        )
        return d


@dataclass
class RunResult:
    """One class at one catalog size and one mock latency."""

    cls: str
    tool: str
    ranking: str | None
    catalog_x: int
    latency_ms: float
    cold: PhaseStats
    warm: PhaseStats
    cancel: PhaseStats
    reference_ok: bool
    reference_problems: list[str]
    refused_by_design: bool
    requests_cold_call: int  # one serial call, fresh caches
    requests_warm_call: int  # one serial call, warm caches
    plan_targets: int | None  # search: targets in the plan (coverage probe)
    rss_before_kb: int | None
    rss_after_kb: int | None
    rss_peak_kb: int

    def to_dict(self) -> dict:
        d = asdict(self)
        for k in ("cold", "warm", "cancel"):
            d[k] = getattr(self, k).to_dict()
        return d


# -- gate evaluation ------------------------------------------------------------


@dataclass(frozen=True)
class GateRow:
    cls: str
    catalog_x: int
    latency_ms: float
    phase: str
    p50_ms: float
    p95_ms: float
    complete_rate: float
    n: int
    pool_timeouts: int
    drained: bool
    passed: bool
    reasons: tuple[str, ...]


def gate_row(
    cls: str, catalog_x: int, latency_ms: float, phase: str, s: PhaseStats, *, reference_ok: bool
) -> GateRow:
    reasons = []
    if not reference_ok:
        reasons.append("no valid reference answer to verify against")
    if s.counted == 0:
        reasons.append("no calls completed")
    if s.p50_ms >= GATE_P50_MS:
        reasons.append(f"p50 {s.p50_ms:.0f} ms >= {GATE_P50_MS:.0f}")
    if s.p95_ms >= GATE_P95_MS:
        reasons.append(f"p95 {s.p95_ms:.0f} ms >= {GATE_P95_MS:.0f}")
    if s.complete_rate < GATE_COMPLETE_RATE:
        reasons.append(f"complete-correct {s.complete_rate:.1%} < {GATE_COMPLETE_RATE:.1%}")
    if s.pool_timeouts:
        reasons.append(f"{s.pool_timeouts} pool timeouts")
    if s.server_pool_timeouts:
        reasons.append(f"{s.server_pool_timeouts} upstream pool timeouts (server side)")
    if not s.drained:
        reasons.append("limiter/admission not drained")
    return GateRow(
        cls,
        catalog_x,
        latency_ms,
        phase,
        round(s.p50_ms, 1),
        round(s.p95_ms, 1),
        round(s.complete_rate, 4),
        s.n,
        s.pool_timeouts + s.server_pool_timeouts,
        s.drained,
        not reasons,
        tuple(reasons),
    )


def gate_rows(results: Sequence[RunResult]) -> list[GateRow]:
    rows = []
    for r in results:
        for phase, stats in (("cold", r.cold), ("warm", r.warm)):
            rows.append(
                gate_row(
                    r.cls, r.catalog_x, r.latency_ms, phase, stats, reference_ok=r.reference_ok
                )
            )
    return rows


def breaking_latency(rows: Sequence[GateRow], cls: str, *, phase: str = "warm") -> float | None:
    """The lowest mock latency at which `cls` fails the gate in `phase` (any catalog size)."""
    failing = [r.latency_ms for r in rows if r.cls == cls and r.phase == phase and not r.passed]
    return min(failing) if failing else None


def rss_verdict(peak_kb: int) -> tuple[bool, str]:
    mb = peak_kb / 1024
    return mb < GATE_RSS_MB, (
        f"peak RSS {mb:.0f} MB of this test process "
        f"({'below' if mb < GATE_RSS_MB else 'ABOVE'} {GATE_RSS_MB:.0f} MB); includes the "
        "interpreter, FastMCP, the mock upstream and the load generator, so it is "
        "an upper-bound indication, not the server's steady RSS"
    )


# -- environments ---------------------------------------------------------------


def grow_catalog(base, multiplier: int):
    """`base` with unrelated synthetic collections until it has at least
    `multiplier` times the collections AND tables (PRD: 10x unrelated entries).

    Returns (catalog, installs) where `installs(upstream)` makes an upstream
    carry the synthetic tables, so the growth is real upstream too.
    """
    if multiplier <= 1:
        return base, lambda upstream: None
    extra_collections = (multiplier - 1) * len(base.collections)
    extra_tables = (multiplier - 1) * len(base.tables)
    per = max(2, math.ceil(extra_tables / extra_collections))
    first = extra_collections // 2
    grown = synthetic_catalog(
        base,
        collections=first,
        tables_per_collection=per,
        database="sg-gov-newsrooms",
        prefix="syn",
    )
    grown = synthetic_catalog(
        grown,
        collections=extra_collections - first,
        tables_per_collection=per,
        database="pdpc",
        prefix="other",
    )
    assert len(grown.collections) >= multiplier * len(base.collections)
    assert len(grown.tables) >= multiplier * len(base.tables)

    def installs(upstream) -> None:
        add_synthetic_tables(upstream, grown, prefix="syn")
        add_synthetic_tables(upstream, grown, prefix="other")

    return grown, installs


class MeteredUpstream(CatalogUpstream):
    """CatalogUpstream plus a sampler of the limiter queue (set `.limiter`).

    The queue is sampled when an upstream request starts and ends, so
    `peak_queued` / `peak_waiting` are lower bounds of the true peaks."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.limiter: Any = None
        self.peak_queued = 0
        self.peak_waiting = 0

    def sample(self) -> None:
        lim = self.limiter
        if lim is None:
            return
        self.peak_queued = max(self.peak_queued, lim.queued_total)
        adm = getattr(lim, "search_admission", None)
        if adm is not None:
            self.peak_waiting = max(self.peak_waiting, adm.waiting)

    async def __call__(self, request):
        self.sample()
        try:
            return await super().__call__(request)
        finally:
            self.sample()

    def reset_records(self) -> None:
        super().reset_records()
        self.peak_queued = 0
        self.peak_waiting = 0


@contextlib.contextmanager
def patched_config(**values: Any) -> Iterator[None]:
    old = {k: getattr(config, k) for k in values}
    try:
        for k, v in values.items():
            setattr(config, k, v)
        yield
    finally:
        for k, v in old.items():
            setattr(config, k, v)


@contextlib.asynccontextmanager
async def sized_env(multiplier: int = 1, *, ranking: str | None = None):
    """A fresh catalog env (caches cold) on the 1x or grown catalog."""
    grown, installs = grow_catalog(config.CATALOG, multiplier)
    upstream = MeteredUpstream()
    installs(upstream)
    values: dict[str, Any] = {"CATALOG": grown}
    if ranking:
        values["SEARCH_RANKING"] = ranking
    with patched_config(**values):
        async with catalog_env(upstream) as env:
            upstream.limiter = env.limiter
            yield env


# -- running ----------------------------------------------------------------------


Clock = Callable[[], float]


def limiter_drained(env: Any) -> bool:
    lim = env.limiter
    adm = getattr(lim, "search_admission", None)
    return not (
        lim.in_flight_total or lim.queued_total or (adm is not None and (adm.in_use or adm.waiting))
    )


def server_pool_timeouts(env: Any) -> int:
    """The server's own count of upstream pool-acquisition timeouts so far
    (counted before any exception translation; see core/http_client.py)."""
    return env.http.pool_timeouts


async def call_once(env: Any, cls: ToolClass, ref: Reference | None, clock: Clock) -> Outcome:
    t0 = clock()
    try:
        res = await env.client.call_tool(cls.tool, cls.args, raise_on_error=False)
        raw: Raw | BaseException = raw_from_result(res)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — every class of failure is reported
        raw = exc
    return classify(cls, raw, ref, (clock() - t0) * 1000)


async def fire(
    env: Any,
    calls: Sequence[ToolClass],
    refs: dict[str, Reference | None],
    *,
    concurrency: int,
    clock: Clock,
    stats: dict[str, PhaseStats],
) -> None:
    """Run `calls` with at most `concurrency` in flight; add each outcome to
    its class's stats; then sample the limiter and upstream."""
    env.upstream.reset_records()
    pool_before = server_pool_timeouts(env)
    sem = asyncio.Semaphore(concurrency)

    async def one(cls: ToolClass) -> None:
        async with sem:
            outcome = await call_once(env, cls, refs.get(cls.name), clock)
        stats[cls.name].add(outcome)

    await asyncio.gather(*(one(c) for c in calls))
    pool_delta = server_pool_timeouts(env) - pool_before
    # Upstream and limiter figures belong to the whole fired batch: attribute
    # them to every class in it (exact for a single-class batch).
    for name in {c.name for c in calls}:
        s = stats[name]
        s.upstream_requests += len(env.upstream.seen)
        s.peak_in_flight = max(s.peak_in_flight, env.upstream.peak_in_flight)
        s.peak_queued_sampled = max(s.peak_queued_sampled, env.upstream.peak_queued)
        s.peak_admission_waiting_sampled = max(
            s.peak_admission_waiting_sampled, env.upstream.peak_waiting
        )
        s.drained = s.drained and limiter_drained(env)
        s.server_pool_timeouts += pool_delta


async def reference_stage(
    classes: Sequence[ToolClass], multiplier: int, clock: Clock
) -> dict[str, dict]:
    """Per class, at zero latency: one serial cold call, one serial warm call.

    Gives the expected rows (from the warm call, validated), the upstream
    requests per call cold and warm, and the plan size of a search."""
    out: dict[str, dict] = {}
    base = config.CATALOG  # before `sized_env` replaces it with the grown catalog
    for cls in classes:
        async with sized_env(multiplier, ranking=cls.ranking) as env:
            cold_res = await env.client.call_tool(cls.tool, cls.args, raise_on_error=False)
            cold_requests = len(env.upstream.seen)
            env.upstream.reset_records()
            warm_res = await env.client.call_tool(cls.tool, cls.args, raise_on_error=False)
            warm_requests = len(env.upstream.seen)
            raw = raw_from_result(warm_res)
            cold_raw = raw_from_result(cold_res)
            # One shared rule (`is_refused_by_design`): exempt only the expected
            # over-cap refusal, on BOTH calls. Anything else is a reference failure
            # (the problem names the error code only, never the query).
            by_design = is_refused_by_design(
                cls, raw, multiplier, base=base
            ) and is_refused_by_design(cls, cold_raw, multiplier, base=base)
            ref, problems = (None, []) if by_design else make_reference(cls, raw)
            if not by_design and raw.is_error:
                problems = [f"the reference call was refused ({error_code(raw.text)})"]
            elif not by_design and expected_refusal(cls, multiplier, base=base) is not None:
                ref, problems = None, ["expected the over-cap scope refusal, got an answer"]
            plan_targets = None
            if cls.kind == "search" and not raw.is_error and not by_design:
                probe = await env.client.call_tool(
                    cls.tool, {**cls.args, "include_coverage": True}, raise_on_error=False
                )
                cov = ((probe.structured_content or {}).get("pagination") or {}).get("coverage")
                plan_targets = len(cov["targets"]) if cov else None
            out[cls.name] = {
                "ref": ref,
                "problems": problems,
                "requests_cold": cold_requests,
                "requests_warm": warm_requests,
                "plan_targets": plan_targets,
                "by_design": by_design,
                "cold_ok": not raw_from_result(cold_res).is_error,
            }
    return out


async def run_class(
    cls: ToolClass,
    reference: dict,
    *,
    multiplier: int,
    latency_s: float,
    concurrency: int = CONCURRENCY,
    cold_rounds: int = 1,
    warm_rounds: int = 2,
    clock: Clock = time.perf_counter,
    mix: Sequence[ToolClass] | None = None,
) -> dict[str, RunResult]:
    """Measure `cls` (or the mixed workload `mix`, keyed by class name).

    cold  : `cold_rounds` bursts, each on a FRESH environment (empty caches,
            every caller arrives while the first fills them).
    warm  : one warm-up call at zero latency, then `warm_rounds` bursts.
    cancel: a burst where half the callers give up mid-flight; the survivors
            must still be complete and the limiter must drain.
    `reference` maps class name -> reference-stage entry.
    """
    calls_per_burst = list(mix) if mix is not None else [cls] * concurrency
    members = {c.name: c for c in calls_per_burst}
    if mix is None and reference[cls.name]["by_design"]:
        calls_per_burst = []  # refused by design: nothing to load
    refs = {n: reference[n]["ref"] for n in members}
    skip = not calls_per_burst
    cold = {n: PhaseStats() for n in members}
    warm = {n: PhaseStats() for n in members}
    cancel = {n: PhaseStats() for n in members}
    rss_before = rss_now_kb()

    if not skip:
        for _ in range(cold_rounds):
            async with sized_env(multiplier, ranking=cls.ranking) as env:
                env.upstream.latency_s = latency_s
                await fire(
                    env, calls_per_burst, refs, concurrency=concurrency, clock=clock, stats=cold
                )

        async with sized_env(multiplier, ranking=cls.ranking) as env:
            for c in members.values():  # warm-up at zero latency
                await env.client.call_tool(c.tool, c.args, raise_on_error=False)
            env.upstream.latency_s = latency_s
            for _ in range(warm_rounds):
                await fire(
                    env, calls_per_burst, refs, concurrency=concurrency, clock=clock, stats=warm
                )

            # cancellations: the first half of the callers give up mid-flight
            env.upstream.reset_records()
            env.upstream.latency_s = latency_s
            sem = asyncio.Semaphore(concurrency)

            async def one(c: ToolClass) -> None:
                async with sem:
                    outcome = await call_once(env, c, refs.get(c.name), clock)
                cancel[c.name].add(outcome)

            tasks = [asyncio.ensure_future(one(c)) for c in calls_per_burst]
            await asyncio.sleep(max(latency_s / 2, 0.0))
            for t in tasks[: len(tasks) // 2]:
                t.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for c, res in zip(calls_per_burst, results, strict=True):
                if isinstance(res, asyncio.CancelledError):
                    cancel[c.name].add(Outcome("cancelled"))
            for name in members:
                cancel[name].drained = limiter_drained(env)
                cancel[name].upstream_requests = len(env.upstream.seen)
                cancel[name].peak_in_flight = env.upstream.peak_in_flight
            cancel[name].upstream_cancelled = env.upstream.cancelled

    rss_after = rss_now_kb()
    peak = rss_peak_kb()
    out: dict[str, RunResult] = {}
    for name, c in members.items():
        ref_info = reference[name]
        out[name] = RunResult(
            cls=name if mix is None else f"{name} (mixed)",
            tool=c.tool,
            ranking=c.ranking,
            catalog_x=multiplier,
            latency_ms=latency_s * 1000,
            cold=cold[name],
            warm=warm[name],
            cancel=cancel[name],
            reference_ok=ref_info["ref"] is not None or ref_info["by_design"],
            reference_problems=list(ref_info["problems"]),
            refused_by_design=ref_info["by_design"],
            requests_cold_call=ref_info["requests_cold"],
            requests_warm_call=ref_info["requests_warm"],
            plan_targets=ref_info["plan_targets"],
            rss_before_kb=rss_before,
            rss_after_kb=rss_after,
            rss_peak_kb=peak,
        )
    return out


# -- stability of one approved collection as the catalog grows ----------------------


@dataclass(frozen=True)
class StabilityCheck:
    cls: str
    what: str
    base: Any
    grown: Any

    @property
    def passed(self) -> bool:
        return self.base == self.grown


def stability_checks(
    base_ref: dict[str, dict], grown_ref: dict[str, dict], names: Sequence[str]
) -> list[StabilityCheck]:
    """PERF-1: dispatch count and plan size of an approved collection do not
    move when unrelated collections are added. Compares reference stages."""
    out = []
    for n in names:
        b, g = base_ref[n], grown_ref[n]
        out.append(
            StabilityCheck(
                n, "upstream requests, cold call", b["requests_cold"], g["requests_cold"]
            )
        )
        out.append(
            StabilityCheck(
                n, "upstream requests, warm call", b["requests_warm"], g["requests_warm"]
            )
        )
        if b["plan_targets"] is not None:
            out.append(StabilityCheck(n, "plan targets", b["plan_targets"], g["plan_targets"]))
        if b["ref"] is not None and g["ref"] is not None and not n.startswith("list_"):
            out.append(StabilityCheck(n, "expected rows", b["ref"].count, g["ref"].count))
    return out


async def browse_probe(multiplier: int) -> dict:
    """The browse path (list_databases, then list_tables of every database):
    which kinds of upstream request does it make, and how many?

    PERF-1: no per-table schema call. Allowed kinds are the per-database
    summary and the one metadata document."""
    async with sized_env(multiplier) as env:
        env.upstream.reset_records()
        await env.client.call_tool("list_databases", {}, raise_on_error=False)
        for db in config.ALLOWED_DATABASES:
            await env.client.call_tool("list_tables", {"database": db}, raise_on_error=False)
        kinds = Counter(s.kind for s in env.upstream.seen)
        per_table = [s for s in env.upstream.seen if s.table is not None]
        return {
            "requests": len(env.upstream.seen),
            "kinds": dict(kinds),
            "per_table_requests": len(per_table),
        }


# -- the whole suite ----------------------------------------------------------------


@dataclass
class Suite:
    mode: str  # virtual | real
    concurrency: int
    latencies_ms: list[float]
    catalog_sizes: list[int]
    results: list[RunResult] = field(default_factory=list)
    mixed: list[RunResult] = field(default_factory=list)
    references: dict[int, dict[str, dict]] = field(default_factory=dict)
    stability: list[StabilityCheck] = field(default_factory=list)
    browse: dict[int, dict] = field(default_factory=dict)
    catalog_counts: dict[int, dict] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    # The classes asked for: the verdict checks that each ran at every size and latency.
    requested_classes: list[str] = field(default_factory=list)
    # The size of the mixed workload asked for (calls per size/latency/ranking).
    mixed_calls: int = 100


async def run_suite(
    classes: Sequence[ToolClass],
    *,
    latencies_ms: Sequence[float],
    catalog_sizes: Sequence[int] = (1, 10),
    concurrency: int = CONCURRENCY,
    cold_rounds: int = 1,
    warm_rounds: int = 2,
    mixed_calls: int = 100,
    clock: Clock = time.perf_counter,
    mode: str = "real",
    progress: Callable[[str], None] | None = None,
) -> Suite:
    suite = Suite(mode, concurrency, list(latencies_ms), list(catalog_sizes))
    suite.requested_classes = [c.name for c in classes]
    suite.mixed_calls = mixed_calls
    say = progress or (lambda _m: None)
    for size in catalog_sizes:
        grown, _ = grow_catalog(config.CATALOG, size)
        suite.catalog_counts[size] = {
            "collections": len(grown.collections),
            "tables": len(grown.tables),
        }
        say(f"reference stage, catalog x{size}")
        suite.references[size] = await reference_stage(classes, size, clock)
        suite.browse[size] = await browse_probe(size)
        for lat in latencies_ms:
            for cls in classes:
                say(f"x{size} {lat:g} ms {cls.name}")
                got = await run_class(
                    cls,
                    suite.references[size],
                    multiplier=size,
                    latency_s=lat / 1000,
                    concurrency=concurrency,
                    cold_rounds=cold_rounds,
                    warm_rounds=warm_rounds,
                    clock=clock,
                )
                suite.results.append(got[cls.name])
            rankings = list(dict.fromkeys(c.ranking for c in classes if c.ranking)) or [None]
            for ranking in rankings if mixed_calls else ():
                members = [c for c in classes if c.ranking in (None, ranking)]
                seq = mixed_sequence(members, mixed_calls)
                say(f"x{size} {lat:g} ms mixed@{RANKING_LABEL.get(ranking, '-')}")
                got = await run_class(
                    seq[0],
                    suite.references[size],
                    multiplier=size,
                    latency_s=lat / 1000,
                    concurrency=concurrency,
                    cold_rounds=cold_rounds,
                    warm_rounds=1,
                    clock=clock,
                    mix=seq,
                )
                for name, r in got.items():
                    r.cls = f"{name} (mixed)"
                    suite.mixed.append(r)
    if len(catalog_sizes) > 1 and catalog_sizes[0] == 1:
        names = [
            c.name
            for c in classes
            if c.name.split("@")[0]
            in (
                "search_default",
                "search_collection",
                "list_tables",
                "describe_table",
                "query_table",
                "fetch",
                "list_databases",
            )
        ]
        for size in catalog_sizes[1:]:
            suite.stability += stability_checks(suite.references[1], suite.references[size], names)
    return suite


def run_suite_virtual(classes: Sequence[ToolClass], **kwargs: Any) -> Suite:
    from tests.perf.virtual_clock import run_virtual, virtual_now

    return run_virtual(lambda: run_suite(classes, clock=virtual_now, mode="virtual", **kwargs))
