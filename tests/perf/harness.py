"""Offline upstream harness for the legacy-contract baseline (PR 0).

Everything here runs in-process: an ``httpx.MockTransport`` plays
``data.zeeker.sg`` using the captured fixtures under ``tests/fixtures/datasette/``
and the real tool stack is driven through the in-memory ``fastmcp.Client``.
No port is ever bound.

What it records per scenario (never query text — paths only):

* ``requests``      number of upstream requests dispatched
* ``paths``         ``/{db}.json``-style paths of those requests, in order
* ``peak_in_flight`` highest number of simultaneously outstanding upstream requests
* ``wall_ms``       wall time of the scenario (informational, never asserted)

Extension points for later PRs (deliberately not built yet): pass ``latency_s``
and drive many ``run_scenario`` coroutines with ``asyncio.gather`` for
50-concurrent mixed loads; swap ``FakeUpstream.databases`` for a 10x synthetic
catalog; cancel the gathered tasks to test cancellation/drain.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC
from datetime import datetime as _dt
from pathlib import Path
from typing import Any

import httpx
from fastmcp import Client

import mcp_zeeker.app  # noqa: F401  (registers the six tools + prompts on the shared FastMCP instance)
from mcp_zeeker import config
from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache
from mcp_zeeker.core.datasette_client import DatasetteClient
from mcp_zeeker.core.fragment_join import ParentPKCache
from mcp_zeeker.core.metadata_cache import MetadataCache
from mcp_zeeker.core.middleware.retrieved_at import RetrievedAtMiddleware, tool_started_at
from mcp_zeeker.server import mcp

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "datasette"
CONTRACT_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "contract" / "legacy_3171d2f"
# Distinct second pages for the cursor round trip (the frozen payloads stay untouched).
CURSOR_PAGES_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "contract" / "cursor_pages"
FROZEN_AT = _dt(2026, 1, 1, tzinfo=UTC)

# sg-law-cookies has no captured /{db}.json fixture; a minimal stand-in.
_COOKIES_DB = {
    "tables": [
        {
            "name": "cookies",
            "hidden": False,
            "count": 45,
            "columns": ["id", "headline", "summary", "date", "source_url"],
            "primary_keys": [],
            "fts_table": "cookies_fts",
        },
        # FTS sidecar (hidden upstream, as live): PUB-1 needs the index
        # columns to confine the search channel to declared fields.
        {
            "name": "cookies_fts",
            "hidden": True,
            "count": None,
            "columns": ["headline", "summary", "cookies_fts", "rank"],
            "primary_keys": [],
            "fts_table": "cookies_fts",
        },
    ]
}
# sg-parliament has no captured /{db}.json fixture either. Its stand-in table
# carries the declared table name (PUB-1 only counts declared tables), so the
# legacy inventory count stays 1, as at 3171d2f and live.
_BARE_DB = {
    "tables": [
        {
            "name": "hansard_reports",
            "hidden": False,
            "count": 1,
            "columns": ["title"],
            "primary_keys": [],
            "fts_table": None,
        }
    ]
}
_COOKIES_SEARCH = {
    "rows": [
        {
            "headline": "Test cookie",
            "summary": "A test cookie from search fixture.",
            "date": "2026-01-01",
            "source_url": "https://www.elitigation.sg/gd/s/2026_SGPHC_1",
        }
    ],
    "columns": ["headline", "summary", "date", "source_url"],
    "next": None,
    "truncated": False,
    "filtered_table_rows_count": 1,
}


def _load(path: Path) -> Any:
    return json.loads(path.read_text())


class FakeUpstream:
    """MockTransport handler serving captured Datasette fixtures.

    ``failures`` maps ``"/{db}/{table}.json"`` (path only) to an HTTP status to
    return instead of the fixture (used for the one-failed-table search).

    A request carrying ``_next`` is accepted only when the value is exactly the
    continuation token page one handed out (the fixture's ``next``); anything else
    answers HTTP 400 and is recorded in ``unexpected_next`` so a wrong decoded token
    can never pass silently. By default page two is page one minus its continuation
    (the shape frozen in the legacy golden); with ``distinct_page_two`` it is the
    separate ``cursor_pages/`` fixture of different rows, when one exists.
    """

    def __init__(
        self,
        latency_s: float = 0.0,
        failures: dict[str, int | str] | None = None,
        *,
        distinct_page_two: bool = False,
    ) -> None:
        self.latency_s = latency_s
        self.failures = failures or {}
        self.distinct_page_two = distinct_page_two
        self.unexpected_next: list[tuple[str, str]] = []
        self.paths: list[str] = []
        self.in_flight = 0
        self.peak_in_flight = 0

    def reset_records(self) -> None:
        self.paths = []
        self.peak_in_flight = 0

    # -- routing ---------------------------------------------------------
    def _route(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = request.url.params
        if path in self.failures:
            mode = self.failures[path]
            if mode == "sql_interrupted":
                return httpx.Response(400, json={"title": "SQL Interrupted"})
            if mode == "timeout":
                raise httpx.ReadTimeout("fake upstream timeout", request=request)
            return httpx.Response(mode, json={"ok": False})
        if path == "/-/metadata.json":
            return httpx.Response(
                200, json=_load(FIXTURES / "database_metadata/_global_metadata.json")
            )
        parts = [p for p in path.split("/") if p]
        if len(parts) == 1 and parts[0].endswith(".json"):
            db = parts[0][: -len(".json")]
            if db == "sg-law-cookies":
                return httpx.Response(200, json=_COOKIES_DB)
            f = FIXTURES / "database_metadata" / f"{db}.json"
            if f.exists():
                return httpx.Response(200, json=_load(f))
            if db in config.ALLOWED_DATABASES:  # no captured fixture (sg-parliament): bare stand-in
                return httpx.Response(200, json=_BARE_DB)
            return httpx.Response(404, json={"ok": False})
        if len(parts) == 2 and parts[1].endswith(".json"):
            db, table = parts[0], parts[1][: -len(".json")]
            return self._table(db, table, params)
        return httpx.Response(404, json={"ok": False})

    def _table(self, db: str, table: str, params: httpx.QueryParams) -> httpx.Response:
        stem = f"{db.replace('-', '_')}__{table}"
        if table == "_zeeker_schemas":
            return httpx.Response(
                200, json={"columns": ["resource_name", "column_definitions"], "rows": []}
            )
        search_value = next(
            (v for k, v in params.multi_items() if k == "_search" or k.startswith("_search_")),
            None,
        )
        if search_value is not None:
            if "ZZZNOMATCHCANARY" in search_value:
                return httpx.Response(
                    200, json=_load(FIXTURES / "search/sg_gov_newsrooms__acra_news__zero_hits.json")
                )
            if db == "sg-law-cookies":
                return httpx.Response(200, json=_COOKIES_SEARCH)
            f = FIXTURES / "search" / f"{stem}.json"
            if f.exists():
                return httpx.Response(200, json=_load(f))
            return httpx.Response(404, json={"ok": False})
        if any(k.endswith("__exact") for k in params):
            f = FIXTURES / f"{stem}__fetch_exact.json"
            if f.exists():
                body = _load(f)
                wanted = {v for k, v in params.multi_items() if k.endswith("__exact")}
                if not any(wanted & {str(x) for x in row.values()} for row in body["rows"]):
                    body = {**body, "rows": [], "filtered_table_rows_count": 0}
                return httpx.Response(200, json=body)
        f = FIXTURES / f"{stem}__light.json"
        if f.exists():
            body = _load(f)
            if "_next" in params:  # cursor round-trip: second page is terminal
                token = params["_next"]
                if body.get("next") is None or token != str(body["next"]):
                    self.unexpected_next.append((f"/{db}/{table}.json", token))
                    return httpx.Response(400, json={"ok": False, "error": "unexpected _next"})
                page2 = CURSOR_PAGES_DIR / f"{stem}__page2.json"
                if self.distinct_page_two and page2.exists():
                    return httpx.Response(200, json=_load(page2))
                body["next"] = None
                body["next_url"] = None
            return httpx.Response(200, json=body)
        return httpx.Response(404, json={"ok": False})

    # -- transport handler ----------------------------------------------
    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        self.in_flight += 1
        self.peak_in_flight = max(self.peak_in_flight, self.in_flight)
        try:
            if self.latency_s:
                await asyncio.sleep(self.latency_s)
            return self._route(request)
        finally:
            self.in_flight -= 1


@dataclass
class Env:
    upstream: FakeUpstream
    client: Client


@contextlib.asynccontextmanager
async def legacy_env(
    *,
    latency_s: float = 0.0,
    failures: dict[str, int | str] | None = None,
    distinct_page_two: bool = False,
) -> AsyncIterator[Env]:
    """Fresh caches + fake upstream + in-memory MCP client, mirroring app lifespan wiring."""
    upstream = FakeUpstream(
        latency_s=latency_s, failures=failures, distinct_page_two=distinct_page_two
    )
    async with httpx.AsyncClient(
        base_url=config.UPSTREAM_URL, transport=httpx.MockTransport(upstream)
    ) as http:
        mc = MetadataCache(http, config.UPSTREAM_URL, ttl=config.METADATA_TTL_SECONDS)
        mc_token = MetadataCache.bind(mc)
        dc = DatasetteClient(http)
        dc_token = DatasetteClient.bind(dc)
        dsc_token = DatabaseSummaryCache.bind(
            DatabaseSummaryCache(dc, ttl=config.DATABASE_SUMMARY_TTL_SECONDS)
        )
        pk_token = ParentPKCache.bind(ParentPKCache())
        try:
            async with Client(mcp) as client:
                yield Env(upstream=upstream, client=client)
        finally:
            ParentPKCache.reset(pk_token)
            DatabaseSummaryCache.reset(dsc_token)
            DatasetteClient.reset(dc_token)
            MetadataCache.reset(mc_token)
            for cls in (MetadataCache, DatasetteClient, DatabaseSummaryCache, ParentPKCache):
                cls.clear_singleton()


def freeze_retrieved_at(monkeypatch) -> None:
    """Bind ``retrieved_at`` to FROZEN_AT (same technique as test_envelope_snapshot)."""

    async def _bind_frozen(self, context, call_next):  # noqa: ARG001
        token = tool_started_at.set(FROZEN_AT)
        try:
            return await call_next(context)
        finally:
            tool_started_at.reset(token)

    monkeypatch.setattr(RetrievedAtMiddleware, "on_call_tool", _bind_frozen)


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------

JUDGMENT_URL = "https://www.elitigation.sg/gd/s/2026_SGDC_136"


@dataclass(frozen=True)
class Scenario:
    """A named sequence of legacy-shaped calls. ``"$cursor"`` in a later call's
    arguments is replaced by ``pagination.next_cursor`` of the previous result."""

    name: str
    calls: tuple[tuple[str, dict], ...]
    failures: dict[str, int | str] = field(default_factory=dict)


SCENARIOS: tuple[Scenario, ...] = (
    Scenario("list_databases", (("list_databases", {}),)),
    Scenario("list_tables", (("list_tables", {"database": "zeeker-judgements"}),)),
    Scenario(
        "describe_table",
        (("describe_table", {"database": "zeeker-judgements", "table": "judgments"}),),
    ),
    Scenario("search_defaults", (("search", {"query": "appeal"}),)),
    Scenario(
        "search_databases_explicit",
        (("search", {"query": "appeal", "databases": ["zeeker-judgements", "sglawwatch"]}),),
    ),
    Scenario(
        "search_databases_json_string",
        (("search", {"query": "appeal", "databases": '["zeeker-judgements"]'}),),
    ),
    Scenario(
        "search_specialist_scope",
        (("search", {"query": "appeal", "databases": ["sg-gov-newsrooms"]}),),
    ),
    Scenario(
        "search_zero_hits",
        (("search", {"query": "ZZZNOMATCHCANARY", "databases": ["sg-gov-newsrooms"]}),),
    ),
    Scenario(
        "search_one_table_failed",
        (("search", {"query": "appeal"}),),
        failures={"/sglawwatch/commentaries.json": 500},
    ),
    Scenario(
        "query_table_light",
        (("query_table", {"database": "zeeker-judgements", "table": "judgments"}),),
    ),
    Scenario(
        "query_table_columns",
        (
            (
                "query_table",
                {
                    "database": "zeeker-judgements",
                    "table": "judgments",
                    "columns": ["citation", "case_name"],
                },
            ),
        ),
    ),
    Scenario(
        "query_table_filter",
        (
            (
                "query_table",
                {
                    "database": "zeeker-judgements",
                    "table": "judgments",
                    "filters": [{"column": "court", "op": "exact", "value": "SGDC"}],
                    "limit": 2,
                },
            ),
        ),
    ),
    Scenario(
        "query_table_cursor_roundtrip",
        (
            ("query_table", {"database": "pdpc", "table": "enforcement_decisions", "limit": 2}),
            (
                "query_table",
                {
                    "database": "pdpc",
                    "table": "enforcement_decisions",
                    "limit": 2,
                    "cursor": "$cursor",
                },
            ),
        ),
    ),
    Scenario(
        "fetch_hit",
        (("fetch", {"database": "zeeker-judgements", "table": "judgments", "url": JUDGMENT_URL}),),
    ),
)


ERROR_SCENARIOS: tuple[tuple[str, str, Scenario], ...] = (
    # (expected catalog code, label, scenario) — every code in docs/errors.md reachable
    # through the in-process MCP client. rate_limited is ASGI-level (see test_contract_errors).
    (
        "unknown_database",
        "describe_table_unknown_database",
        Scenario(
            "describe_table_unknown_database",
            (("describe_table", {"database": "nope", "table": "judgments"}),),
        ),
    ),
    (
        "unknown_table",
        "list_tables_unknown_table_describe",
        Scenario(
            "describe_table_unknown_table",
            (("describe_table", {"database": "zeeker-judgements", "table": "nope"}),),
        ),
    ),
    (
        "unknown_column",
        "query_table_unknown_sort_column",
        Scenario(
            "query_table_unknown_column",
            (
                (
                    "query_table",
                    {"database": "zeeker-judgements", "table": "judgments", "sort": "nope"},
                ),
            ),
        ),
    ),
    (
        "invalid_filter_op",
        "query_table_bad_filter_op",
        Scenario(
            "query_table_bad_filter_op",
            (
                (
                    "query_table",
                    {
                        "database": "zeeker-judgements",
                        "table": "judgments",
                        "filters": [{"column": "court", "op": "in", "value": "SGDC"}],
                    },
                ),
            ),
        ),
    ),
    (
        "invalid_cursor",
        "query_table_garbage_cursor",
        Scenario(
            "query_table_garbage_cursor",
            (
                (
                    "query_table",
                    {
                        "database": "zeeker-judgements",
                        "table": "judgments",
                        "cursor": "not-a-cursor",
                    },
                ),
            ),
        ),
    ),
    (
        "invalid_query",
        "search_empty_query",
        Scenario("search_empty_query", (("search", {"query": "   "}),)),
    ),
    (
        "unsupported_table_for_fetch",
        "fetch_table_without_url_column",
        Scenario(
            "fetch_unsupported_table",
            (
                (
                    "fetch",
                    {
                        "database": "pdpc",
                        "table": "enforcement_decisions_fragments",
                        "url": "https://example.com/x",
                    },
                ),
            ),
        ),
    ),
    (
        "not_found",
        "fetch_unknown_url",
        Scenario(
            "fetch_not_found",
            (
                (
                    "fetch",
                    {
                        "database": "zeeker-judgements",
                        "table": "judgments",
                        "url": "https://www.elitigation.sg/gd/s/does-not-exist",
                    },
                ),
            ),
        ),
    ),
    (
        "upstream_unavailable",
        "list_databases_upstream_timeout",
        Scenario(
            "list_databases_timeout",
            (("list_databases", {}),),
            failures={"/sg-parliament.json": "timeout"},
        ),
    ),
    # At 3171d2f list_tables did not map timeouts and the raw upstream exception
    # message reached the client (golden kept as captured). PR 12 (SAFE-1) maps it
    # to upstream_unavailable; see expected_corrections.json.
    (
        "upstream_unavailable",
        "list_tables_upstream_timeout",
        Scenario(
            "list_tables_timeout",
            (("list_tables", {"database": "zeeker-judgements"}),),
            failures={"/zeeker-judgements.json": "timeout"},
        ),
    ),
    # Pins CURRENT behaviour: query_table maps an upstream timeout/SQL-interrupt to
    # upstream_unavailable (only discovery tools emit query_timeout). See PR 0 report.
    (
        "upstream_unavailable",
        "query_table_upstream_timeout",
        Scenario(
            "query_table_timeout",
            (("query_table", {"database": "zeeker-judgements", "table": "judgments"}),),
            failures={"/zeeker-judgements/judgments.json": "timeout"},
        ),
    ),
    (
        "upstream_unavailable",
        "query_table_sql_interrupted",
        Scenario(
            "query_table_sql_interrupted",
            (("query_table", {"database": "zeeker-judgements", "table": "judgments"}),),
            failures={"/zeeker-judgements/judgments.json": "sql_interrupted"},
        ),
    ),
    (
        "upstream_unavailable",
        "list_databases_upstream_down",
        Scenario(
            "list_databases_upstream_down",
            (("list_databases", {}),),
            failures={"/sg-parliament.json": 500},
        ),
    ),
)


def _resolve_args(args: dict, last: dict | None) -> dict:
    if "$cursor" in args.values():
        cursor = ((last or {}).get("pagination") or {}).get("next_cursor")
        assert cursor, "scenario expected a next_cursor from the previous call"
        return {k: (cursor if v == "$cursor" else v) for k, v in args.items()}
    return args


def serialize_result(result) -> dict:
    """Wire view of a tool result: structured content + each text content block."""
    return {
        "is_error": bool(result.is_error),
        "structured_content": result.structured_content,
        "text_blocks": [getattr(c, "text", None) for c in result.content],
    }


async def run_calls(
    client: Client, calls: tuple[tuple[str, dict], ...] | list[tuple[str, dict]]
) -> list[dict]:
    """Run calls sequentially; returns one serialized record per call."""
    out: list[dict] = []
    last: dict | None = None
    for tool, args in calls:
        args = _resolve_args(args, last)
        result = await client.call_tool(tool, args, raise_on_error=False)
        rec = {"tool": tool, "arguments": args, **serialize_result(result)}
        out.append(rec)
        last = rec["structured_content"]
    return out


@dataclass
class Measurement:
    requests: int
    paths: list[str]
    peak_in_flight: int
    wall_ms: float


async def measure(env: Env, calls) -> tuple[list[dict], Measurement]:
    env.upstream.reset_records()
    t0 = time.perf_counter()
    records = await run_calls(env.client, calls)
    wall = (time.perf_counter() - t0) * 1000
    up = env.upstream
    return records, Measurement(len(up.paths), list(up.paths), up.peak_in_flight, wall)


def dump_json(obj: Any) -> str:
    return json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
