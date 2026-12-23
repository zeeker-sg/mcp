"""
Search tool handler — cross-database FTS preview rows (D-01 / D4-15 / D4-19).

D-01: Per-domain grouping. The single search handler lives here; plan
construction (`core.search_plan.build_search_plan`), plan resolution
(`core.search.resolve_plan`), the concurrent fan-out
(`core.search.fan_out_search`) and the pure helpers live in `core/`.

One dispatch path (SRCH-1):

    validate → build plan → resolve against live metadata → dispatch → merge → envelope

Validation order (every rejection happens BEFORE any upstream call):
  1. empty-query gate (strip() check BEFORE escape — Pitfall 2 prevents the
     empty `""` FTS5 syntax error upstream)            → invalid_query
  2. limit range (D4-11 — Pydantic Field(ge=1, le=100) is primary; the
     direct-caller path bypasses it)                    → invalid_query
  3. scope, in `core.search_plan.build_search_plan`:
       collections count, both selectors, unknown collection, query-only
       collection                                       → invalid_query
       unknown database                                 → unknown_database
       more than config.SEARCH_MAX_PLAN_TARGETS pairs   → invalid_query
Then:
  4. discovery: ONE database summary per database the plan touches
  5. resolution: each planned target is executable or closed (per target)
  6. FTS5 escape (D4-08) — escape_user_query on the ranked modes (phrase-
     intent dispatch between escape_fts5 for quoted queries and
     escape_fts5_terms for term-level implicit AND, per issue #12);
     escape_fts5 phrase wrap when SEARCH_RANKING="legacy" so the legacy
     flag reproduces the pre-#12 behavior byte-identically (the eval's A0
     baseline). Every FTS5 operator is neutralized on both paths.
  7. fan_out_search dispatch (D4-05 / D4-06)
  8. all-fail mapping (D4-09 case (c) — all-400 → invalid_query; otherwise
     upstream_unavailable) + D4-13 defense-in-depth post-filter + envelope

INJ-05 / D3-09 / D4-07: NO user query string, collection ID or filter value
interpolates into any ToolError message, log line, or structlog binding
emitted from this module. Every error routes through a sole-emission helper
(`raise_invalid_query`, `raise_invalid_search_scope`,
`raise_unknown_database`) with a FIXED literal message. The lone
upstream-unavailable raise site uses a fixed literal string —
"upstream_unavailable: all search targets failed".

SRCH-1: the scope is DECLARED. A table is searched only through a collection
in config.CATALOG; a table upstream indexes but no collection lists is never
planned, so a new feed cannot join a search through index discovery.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Annotated

import structlog
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BeforeValidator, Field

from mcp_zeeker import config
from mcp_zeeker.core.config_lookup import public_surface
from mcp_zeeker.core.envelope import Envelope
from mcp_zeeker.core.fts_escape import escape_fts5, escape_user_query
from mcp_zeeker.core.search import (
    FragmentSource,
    dispatch_order,
    fan_out_search,
    log_closed_targets,
    resolve_plan,
)
from mcp_zeeker.core.search_plan import (
    PlanTarget,
    ScopeProblem,
    ScopeRejected,
    SearchPlan,
    UnknownDatabase,
    build_search_plan,
    query_only_collection_ids,
    searchable_collection_ids,
)
from mcp_zeeker.core.visibility import (
    _get_database_summary,
    _visible_tables,
    raise_invalid_query,
    raise_invalid_search_scope,
    raise_unknown_database,
)
from mcp_zeeker.server import mcp
from mcp_zeeker.tools._param_coercion import _coerce_json_list

log = structlog.get_logger()


# SRCH-1: the scope sentences are generated from config so they cannot drift
# from SEARCH_DEFAULT_DATABASES / ALLOWED_DATABASES (sg-parliament was once
# missing from a hand-written list).
_COUNT_WORDS = ("No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine")


def _join_names(names: list[str]) -> str:
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def _count_word(n: int) -> str:
    return _COUNT_WORDS[n] if n < len(_COUNT_WORDS) else str(n)


def _explicit_only_databases() -> list[str]:
    return [db for db in config.ALLOWED_DATABASES if db not in config.SEARCH_DEFAULT_DATABASES]


def _scope_sentences() -> str:
    """Default-scope and explicit-only sentences for the search description."""
    blurbs = config.SEARCH_DATABASE_BLURBS
    default = _join_names([f"{db} ({blurbs[db]})" for db in config.SEARCH_DEFAULT_DATABASES])
    explicit = _explicit_only_databases()
    sentences = f"By default searches the core corpora only: {default}. "
    if explicit:
        # "db: blurb" entries; a blurb may itself end a sentence (the Open
        # Hansard attribution is verbatim and ends with a period).
        listed = "; ".join(f"{db}: {blurbs[db]}" for db in explicit)
        noun = "database is" if len(explicit) == 1 else "databases are"
        end = " " if listed.endswith(".") else ". "
        sentences += (
            f"{_count_word(len(explicit))} specialist {noun} searched ONLY when "
            f"explicitly listed in `databases`: {listed}{end}"
        )
    return sentences


def _databases_field_description() -> str:
    """`databases` parameter description, generated from the same config."""
    text = (
        "Optional list of databases to search. Omitted (or empty) searches the "
        f"default core scope: {_join_names(list(config.SEARCH_DEFAULT_DATABASES))}."
    )
    explicit = _explicit_only_databases()
    if explicit:
        text += (
            " List databases explicitly to reach the specialist corpora "
            f"({_join_names(explicit)}) or to narrow to a single database."
        )
    return text


def _collections_field_description() -> str:
    """`collections` parameter description, generated from the catalog."""
    denylist = config.SEARCH_DENYLIST_PATTERNS
    searchable = searchable_collection_ids(config.CATALOG, denylist=denylist)
    text = (
        "Optional list of 1-9 collection IDs to search by kind of evidence, instead of "
        f"`databases`: {', '.join(searchable)}. Pass one selector, not both: with "
        "`collections`, omit `databases` or pass null. Duplicates are ignored."
    )
    query_only = query_only_collection_ids(config.CATALOG, denylist=denylist)
    if query_only:
        verb = "is" if len(query_only) == 1 else "are"
        text += f" {_join_names(list(query_only))} {verb} query-only: use query_table."
    return text


# D4-15 (as amended by issue #12) — ends with config.TOOL_TRAILER (INJ-01 /
# ANNO-02), mentions auto-discovery semantics, preview-field null possibility,
# heavy-text exclusion, relevance ranking (BM25 within sources + reciprocal-
# rank fusion across sources — issue #12 Phase 2), drill-down hint,
# default/max limits, and the anonymous-tier rate-limit literal (ANNO-03).
_SEARCH_DESCRIPTION = (
    "Full-text search across Singapore legal databases on data.zeeker.sg. "
    + _scope_sentences()
    + "Searchable tables are the reviewed tables of each collection; one without "
    "a full-text index upstream is skipped. "
    "Or pass `collections` (IDs: "
    'list_databases(view="collections")) to search by kind of evidence, e.g. '
    '["guidance", "enforcement"]; never both selectors. '
    "Returns preview rows with title, date, summary, url, database, table — "
    "any field except database/table may be null when the source table doesn't "
    "have a matching column. Heavy text columns are never inlined; instead each "
    "row carries match_context, a short quotation-length extract around the "
    "match showing why the row matched (from the best-matching passage on "
    "body-text matches; null when unavailable). "
    "Results are relevance-ranked: BM25 scoring within each source table, then "
    "reciprocal-rank fusion merges the per-table rankings into one list (a "
    "document surfacing in multiple sources ranks higher — use the `databases` "
    "parameter to scope). "
    "When pagination.upstream_total_hits exceeds returned counts, narrow the query "
    "or follow up with query_table to drill into a specific table. "
    "When pagination.failed_tables > 0 the results are incomplete: some "
    "sources failed or timed out, so retry with a narrower `databases` scope. "
    "Default limit 20, max 100. "
    "Rate limits: 20/burst, 60/minute, 5000/day per IP. " + config.TOOL_TRAILER
)


@dataclass(frozen=True)
class Hit:
    """One merged search row and the plan target that produced it.

    `row` is the dict that is served. `target` says which collection, public
    table and channel the row came from (for a row fused from several lists,
    the list where it ranked best — the row `_rrf_merge` kept). Row-level
    evidence labels are attached from `target` in `_emit_rows`.
    """

    row: dict
    target: PlanTarget


def _emit_rows(hits: list[Hit], plan: SearchPlan) -> list[dict]:
    """The rows to serve, in merged order — THE place to attach per-row
    labels derived from each hit's plan target. Legacy responses carry no
    extra row key, so today this returns the rows unchanged."""
    return [hit.row for hit in hits]


def _plan_for(databases: list[str] | None, collections: list[str] | None) -> SearchPlan:
    """Build the frozen plan for this request, or raise the fixed error."""
    unknown_database: str | None = None
    problem: ScopeProblem | None = None
    try:
        return build_search_plan(
            config.CATALOG,
            databases=databases,
            collections=collections,
            allowed_databases=config.ALLOWED_DATABASES,
            # Same decision the collection directory shows (CAT-2).
            passages=config.passage_search_enabled(),
            max_targets=config.SEARCH_MAX_PLAN_TARGETS,
            denylist=config.SEARCH_DENYLIST_PATTERNS,
        )
    except UnknownDatabase as exc:
        unknown_database = exc.database
    except ScopeRejected as exc:
        problem = exc.problem
    # Raised outside the except blocks so the ToolError carries no chained
    # exception context.
    if unknown_database is not None:
        raise_unknown_database(unknown_database)
    assert problem is not None
    raise_invalid_search_scope(problem)


@mcp.tool(
    name="search",
    description=_SEARCH_DESCRIPTION,
    annotations=ToolAnnotations(
        read_only_hint=True,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def search(
    query: Annotated[
        str,
        Field(
            description=(
                "Full-text query. Terms are matched independently and combined "
                "with AND (all terms must appear in a row, in any order or "
                "position). Wrap the whole query in double quotes to require an "
                "exact adjacent phrase instead. FTS5 operators (OR, NEAR, "
                "column filters, wildcards) are escaped server-side and matched "
                "literally, so they carry no special meaning here."
            )
        ),
    ],
    databases: Annotated[
        list[str] | None,
        BeforeValidator(_coerce_json_list),
        Field(
            default=None,
            description=_databases_field_description(),
        ),
    ] = None,
    limit: Annotated[
        int,
        Field(
            default=20,
            ge=1,
            le=100,
            description="Max rows to return; default 20, max 100.",
        ),
    ] = 20,
    collections: Annotated[
        list[str] | None,
        BeforeValidator(_coerce_json_list),
        Field(
            default=None,
            description=_collections_field_description(),
        ),
    ] = None,
) -> Envelope:
    """Cross-database FTS search (SEARCH-01..06, D4-15 / D4-19, SRCH-1).

    See the module docstring for the validation order and the dispatch path.
    """
    # Step 1: empty-query gate (D4-19 step 1 — fires BEFORE escape).
    # The strip() check catches both "" and "   ". escape_fts5("") would produce
    # an FTS5 syntax error upstream — Pitfall 2.
    if not query.strip():
        raise_invalid_query()

    # Step 2: belt-and-suspenders limit clamp (D4-11 — Pydantic Field(ge=1, le=100)
    # is the primary gate via FastMCP dispatch; direct-caller path bypasses it).
    if limit < 1 or limit > 100:
        raise_invalid_query()

    # Step 3: the frozen plan (SRCH-1). Built from the declared catalog and the
    # request only — no upstream call has happened yet, and none happens if
    # the scope is rejected. Default (no selector, or an empty `databases`) =
    # the collections declared `default_search`; specialist collections are
    # reached by naming their database or collection.
    plan = _plan_for(databases, collections)

    # Step 4: discovery — ONE summary per database the plan touches (#6b / #9
    # request-scoped memoization; a database outside the plan is never
    # contacted). The same snapshot feeds resolution and the Step 9
    # post-filter.
    discovery_start = time.perf_counter()
    summaries = {db: await _get_database_summary(db) for db in plan.databases}

    # Step 5: resolution (PUB-1) — each planned target is executable or closed.
    # Nothing is dropped: `resolved` has one entry per planned target.
    resolved = resolve_plan(plan, summaries)
    log_closed_targets(resolved)
    # Legacy dispatch order (alphabetical DB, upstream table order, records
    # then passages) — deterministic round-robin slots on legacy/bm25 and RRF
    # tie-break stability on bm25_rrf (D4-05 / issue #12 Phase 2).
    executable = dispatch_order(resolved, summaries)
    target_tables: list[tuple[str, str, dict[str, str | None]]] = []
    # Issue #12: per-table FTS discovery metadata for the BM25 SQL path.
    fts_info: dict[tuple[str, str], tuple[str, list[str]]] = {}
    # Issue #12 Phase 3: fragment passage-search sources (MaxP rollup — rows
    # surface as PARENT rows). None exist in legacy mode.
    fragment_sources: list[tuple[str, FragmentSource]] = []
    # Which plan target each merge-input list belongs to.
    list_targets: dict[tuple[str, str], PlanTarget] = {}
    for r in executable:
        db = r.target.database
        if r.record is not None:
            target_tables.append((db, r.record.table, r.record.preview))
            fts_info[(db, r.record.table)] = (r.record.fts_table, list(r.record.fts_columns))
            list_targets[(db, r.record.table)] = r.target
        elif r.passage is not None:
            fragment_sources.append((db, r.passage))
            list_targets[(db, r.passage.merge_key)] = r.target
    discovery_ms = int((time.perf_counter() - discovery_start) * 1000)

    # Empty-target short-circuit (D4-03 — multi-DB provenance applies): no
    # planned target can run right now.
    if not target_tables and not fragment_sources:
        # #6a / #8: emit timing even on short-circuit so the event is always
        # present for a search call (fan_out_ms and post_filter_ms are 0).
        log.info(
            "search_timing",
            tool="search",
            discovery_ms=discovery_ms,
            fan_out_ms=0,
            post_filter_ms=0,
        )
        return Envelope.for_search_results(
            rows=[],
            upstream_total_hits={},
            failed_tables=0,
        )

    # Step 6: FTS5 escape (D4-08 / issue #12). This is the SOLE escape
    # call-site in the handler — the orchestrator passes the escaped string
    # through to upstream without re-wrapping.
    # - SEARCH_RANKING="legacy": escape_fts5 phrase wrap, byte-identical to
    #   the pre-#12 behavior (the flag is the rollback path and the eval's A0
    #   baseline — it must reproduce today's semantics exactly).
    # - ranked modes ("bm25"/"bm25_rrf"): escape_user_query phrase-intent
    #   dispatch — a query enclosed in double quotes is an explicit phrase
    #   (escape_fts5 on the inner text, adjacency required); anything else is
    #   escaped term-by-term (escape_fts5_terms — FTS5 implicit AND, adjacency
    #   NOT required, letting bm25() rank partial proximity).
    # Every FTS5 operator is neutralized on both paths.
    if config.SEARCH_RANKING == "legacy":
        escaped = escape_fts5(query)
    else:
        escaped = escape_user_query(query)

    # Step 7: concurrent fan-out (D4-05 / D4-06). Per-table fetch quota equals
    # `limit` per D4-05. Issue #12: fts_info routes tables through the BM25
    # SQL path when SEARCH_RANKING != "legacy"; Phase 3: fragment_sources adds
    # MaxP passage lists to the same fan-out (same semaphore + fan-out budget
    # — no extra latency budget). `origins` records which list each row came
    # from so every merged row keeps its plan target.
    fan_out_start = time.perf_counter()
    origins: dict[int, tuple[str, str]] = {}
    rows, upstream_total_hits, failed_tables, failure_statuses = await fan_out_search(
        escaped, target_tables, limit, fts_info, fragment_sources, origins=origins
    )
    fan_out_ms = int((time.perf_counter() - fan_out_start) * 1000)

    # Step 8: all-fail mapping (D4-09 case (c) / 04-RESEARCH §3.7). When every
    # dispatched table failed, inspect the failure statuses:
    #   - ALL 400  → invalid_query (defensive belt-and-suspenders against an
    #     FTS5 syntax error that escape_fts5 somehow missed; expected unreachable
    #     in production given the escape contract — RESEARCH §3.6).
    #   - any other status (5xx, transport, mixed) → upstream_unavailable.
    # The 400-only path uses the sole-emission helper to preserve counter-patch
    # identity (D4-09 / D2-15). Issue #12 Phase 3: fragment sources are
    # dispatch targets too, so "every dispatched target failed" counts them.
    dispatched = len(target_tables) + len(fragment_sources)
    if failed_tables == dispatched and failed_tables > 0:
        if all(s == 400 for s in failure_statuses):
            raise_invalid_query()
        # Fixed-literal message — INJ-05; no query string echoed.
        raise ToolError("upstream_unavailable: all search targets failed") from None

    # Step 9: D4-13 defense-in-depth post-filter — re-check each returned row's
    # (db, table) against the public tables of the SAME discovery snapshot
    # (#6b / #9: no additional get_database calls).
    post_filter_start = time.perf_counter()
    discovery_visible = {db: set(public_surface(db, summary)) for db, summary in summaries.items()}
    hits: list[Hit] = []
    for r in rows:
        db_for_row = r["database"]
        visible = discovery_visible.get(db_for_row)
        if visible is None:
            # A row from a database the plan did not touch cannot happen in
            # normal operation; fall back to a live check rather than trust it.
            visible = await _visible_tables(db_for_row)
        if r["table"] in visible:
            hits.append(Hit(row=r, target=list_targets[origins[id(r)]]))
    post_filter_ms = int((time.perf_counter() - post_filter_start) * 1000)

    # #6a / #8: Emit search sub-timings as a separate event so the tool_call
    # schema test stays independent (same pattern as SESSION_START_FIELDS).
    # The request_id / ip_prefix are inherited from contextvars bound by
    # RequestIdMiddleware; tool is bound here. INJ-05: no query string bound.
    log.info(
        "search_timing",
        tool="search",
        discovery_ms=discovery_ms,
        fan_out_ms=fan_out_ms,
        post_filter_ms=post_filter_ms,
    )

    # Step 10: slice to limit (belt-and-suspenders — fan_out_search already
    # merged with per_table_limit=limit).
    hits = hits[:limit]

    # Step 11: emit via the multi-DB provenance factory (D4-16). database=None,
    # table=None, license=LICENSE_MIXED — set inside the factory.
    return Envelope.for_search_results(
        rows=_emit_rows(hits, plan),
        upstream_total_hits=upstream_total_hits,
        failed_tables=failed_tables,
    )
