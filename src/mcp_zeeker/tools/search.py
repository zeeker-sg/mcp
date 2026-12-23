"""
Search tool handler — cross-database FTS preview rows (D-01 / D4-15 / D4-19).

D-01: Per-domain grouping. The single search handler lives here; plan
construction (`core.search_plan.build_search_plan`), plan resolution
(`core.search.resolve_plan`), the concurrent executor
(`core.search.execute_plan`), the coverage report
(`core.search_coverage.build_coverage`) and the pure helpers live in `core/`.

One dispatch path (SRCH-1 / SRCH-2):

    validate → build plan → resolve against live metadata → dispatch
             → one outcome per planned target → merge → envelope (+ coverage)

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
  4. discovery: ONE database summary per database the plan touches, read
     in parallel inside config.SEARCH_DISCOVERY_TIMEOUT_S. A summary that
     cannot be read, or is not there in time, closes that database's
     targets (`metadata_unavailable`); it does not fail the search.
  5. resolution: each planned target is executable or closed (per target)
  6. FTS5 escape (D4-08) — escape_user_query on the ranked modes (phrase-
     intent dispatch between escape_fts5 for quoted queries and
     escape_fts5_terms for term-level implicit AND, per issue #12);
     escape_fts5 phrase wrap when SEARCH_RANKING="legacy" so the legacy
     flag reproduces the pre-#12 behavior byte-identically (the eval's A0
     baseline). Every FTS5 operator is neutralized on both paths.
  7. whole-search admission, then execute_plan dispatch (D4-05 / D4-06,
     PERF-1): the search takes one admission permit per dispatchable target
     before dispatching any; refused in time → upstream_unavailable
     ("search capacity is busy"), nothing dispatched. Otherwise exactly one
     outcome per planned target — completed, skipped (never dispatched) or
     failed (a target out of time: `deadline`).
  8. no target completed → error, never an empty success (SRCH-2):
       every dispatched target answered 400 → invalid_query (D4-09 (c))
       anything else, including nothing dispatched → upstream_unavailable
  9. D4-13 defense-in-depth post-filter + envelope. `pagination.coverage` is
     attached for a collection search or `include_coverage=true`, and
     omitted entirely otherwise.

INJ-05 / D3-09 / D4-07: NO user query string, collection ID or filter value
interpolates into any ToolError message, log line, or structlog binding
emitted from this module. Every error routes through a sole-emission helper
(`raise_invalid_query`, `raise_invalid_search_scope`,
`raise_unknown_database`, `raise_search_unavailable`, `raise_search_shed`)
with a FIXED literal message.

SRCH-1: the scope is DECLARED. A table is searched only through a collection
in config.CATALOG; a table upstream indexes but no collection lists is never
planned, so a new feed cannot join a search through index discovery.
"""

from __future__ import annotations

import time
from typing import Annotated

import anyio
import structlog
from mcp.types import ToolAnnotations
from pydantic import BeforeValidator, Field

from mcp_zeeker import config
from mcp_zeeker.core import deadline
from mcp_zeeker.core.config_lookup import PublicTable, public_surface
from mcp_zeeker.core.datasette_client import DatabaseSummary, DatasetteClient, UpstreamCallFailed
from mcp_zeeker.core.envelope import Envelope, SearchEnvelope
from mcp_zeeker.core.errors import raise_search_shed, raise_search_unavailable
from mcp_zeeker.core.evidence import TableLabels, labelled_row, table_labels
from mcp_zeeker.core.fts_escape import escape_fts5, escape_user_query
from mcp_zeeker.core.search import (
    Hit,
    ResolvedTarget,
    SearchRun,
    TargetStatus,
    dispatch_order,
    execute_plan,
    log_closed_targets,
    resolve_plan,
)
from mcp_zeeker.core.search_coverage import build_coverage, outcome_counts
from mcp_zeeker.core.search_plan import (
    ScopeProblem,
    ScopeRejected,
    SearchPlan,
    Selector,
    UnknownDatabase,
    build_search_plan,
    query_only_collection_ids,
    searchable_collection_ids,
)
from mcp_zeeker.core.upstream_limiter import SearchAdmission, SearchShed
from mcp_zeeker.core.visibility import (
    _get_database_summary,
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
    "record matching in its own text and its passages ranks higher; rows of "
    "different tables that share a URL stay separate rows — use the `databases` "
    "parameter to scope). "
    "When pagination.upstream_total_hits exceeds returned counts, narrow the query "
    "or follow up with query_table to drill into a specific table. "
    "When pagination.failed_tables > 0 the results are incomplete: some "
    "sources failed, timed out or could not be searched, so retry with a "
    "narrower scope. pagination.coverage (returned with `collections` or "
    "include_coverage=true) lists what was searched, what was not, and why. "
    "Default limit 20, max 100. "
    "Rate limits: 20/burst, 60/minute, 5000/day per IP. " + config.TOOL_TRAILER
)


def _emit_rows(
    hits: list[Hit],
    plan: SearchPlan,
    *,
    coverage: bool,
    surfaces: dict[str, dict[str, PublicTable]] | None = None,
) -> list[dict]:
    """The rows to serve, in merged order.

    `coverage` is True when this response carries `pagination.coverage` (a
    collection search or `include_coverage=true`): each row then gains the
    EVID-1 evidence labels (`core.evidence`) — collection, source_type,
    summary_origin, text_policy and lookup — derived from its plan target
    (`hit.target`) and the catalog, with the lookup route checked against
    `surfaces` (the resolver's view in this search's own discovery
    snapshot). O(1) per row, no upstream request. A legacy response
    (`coverage=False`) returns the rows unchanged: no new key, no null."""
    if not coverage:
        return [hit.row for hit in hits]
    per_table: dict[tuple[str, str], TableLabels] = {}
    out: list[dict] = []
    for hit in hits:
        key = (hit.target.database, hit.target.table)
        labels = per_table.get(key)
        if labels is None:
            public = (surfaces or {}).get(key[0], {}).get(key[1])
            labels = per_table[key] = table_labels(key[0], key[1], public)
        out.append(labelled_row(hit.row, hit.target.collection, labels))
    return out


async def _summary_or_none(database: str) -> DatabaseSummary | None:
    """This database's summary, or None when it cannot be read right now.

    A database whose metadata is unavailable does not fail the search: its
    planned targets are skipped (`metadata_unavailable`) and the rest of the
    plan runs. ValueError covers a response that is not the expected JSON.
    The log binds the database and the error class only (INJ-05).
    """
    try:
        return await _get_database_summary(database)
    except (UpstreamCallFailed, ValueError) as exc:
        log.warning(
            "search_metadata_unavailable",
            database=database,
            error_class=type(exc).__name__,
        )
        return None


async def _discover(databases: tuple[str, ...]) -> dict[str, DatabaseSummary | None]:
    """One summary per database the plan touches, read in parallel inside
    the discovery budget (PERF-1). A database whose summary failed, or is
    still not there when the budget ends, maps to None — its targets are
    skipped and the rest of the plan runs. A summary that arrives late is
    not lost: the shared refresh keeps running and fills the cache."""
    found: dict[str, DatabaseSummary | None] = dict.fromkeys(databases)
    answered: set[str] = set()

    async def one(database: str) -> None:
        found[database] = await _summary_or_none(database)
        answered.add(database)

    with deadline.budget(
        config.SEARCH_DISCOVERY_TIMEOUT_S,
        reserve=config.SEARCH_MERGE_RESERVE_S + config.SEARCH_ADMISSION_MIN_DISPATCH_S,
    ):
        async with anyio.create_task_group() as tg:
            for database in databases:
                tg.start_soon(one, database)
    for database in databases:
        if database not in answered:
            log.warning(
                "search_metadata_unavailable",
                database=database,
                error_class="DiscoveryTimeout",
            )
    return found


def _search_admission() -> SearchAdmission | None:
    """The process's whole-search admission, or None when the upstream
    client has no limiter (a bare client in a unit test)."""
    try:
        limiter = DatasetteClient.current().upstream_limiter
    except RuntimeError:
        return None
    return None if limiter is None else limiter.search_admission


def _log_admission(outcome: str, admission: SearchAdmission, weight: int, wait_ms: float) -> None:
    deadline.emit_request_budget(
        "search",
        outcome,
        admission_wait_ms=int(wait_ms),
        admission_weight=weight,
        admission_in_use=admission.in_use,
        admission_waiting=admission.waiting,
    )


async def _dispatch(
    escaped: str, resolved: list[ResolvedTarget], order: list[ResolvedTarget], limit: int
) -> SearchRun | None:
    """Admit the search as a whole, then dispatch it (PERF-1).

    The search takes one admission permit per target it will dispatch BEFORE
    it dispatches any, so once admitted every target finds a slot at once.
    Each permit goes back as soon as its target has finished.
    Admission wait and fan-out share the dispatch budget
    (config.SEARCH_DISPATCH_TIMEOUT_S, cut to what the request deadline
    leaves); the fan-out is additionally capped by its own budget. Nothing is
    held while waiting: discovery is over and no slot has been taken.

    Returns None when the search was refused admission (nothing dispatched).
    """
    admission = _search_admission()
    if admission is None or not order:
        return await execute_plan(escaped, resolved, order, limit)
    dispatch_s = deadline.clamp(
        config.SEARCH_DISPATCH_TIMEOUT_S, reserve=config.SEARCH_MERGE_RESERVE_S
    )
    started = anyio.current_time()
    try:
        async with admission.admit(
            len(order),
            max_wait_s=dispatch_s - config.SEARCH_ADMISSION_MIN_DISPATCH_S,
            run_within_s=dispatch_s,
        ) as grant:
            if grant.waited:
                _log_admission("queued", admission, grant.weight, grant.wait_ms)
            left = dispatch_s - (anyio.current_time() - started)
            return await execute_plan(
                escaped,
                resolved,
                order,
                limit,
                budget_s=min(config.SEARCH_FAN_OUT_TIMEOUT_S, left),
                # A permit is one upstream request in flight: give each back
                # as its target finishes, so one slow table keeps one permit
                # and not this search's whole share.
                on_target_done=lambda: admission.target_done(grant.token),
            )
    except SearchShed:
        # Raised only while waiting for admission: nothing was dispatched.
        pass
    _log_admission(
        "shed", admission, min(len(order), admission.width), (anyio.current_time() - started) * 1000
    )
    return None


def _log_outcomes(run: SearchRun) -> None:
    """One aggregate `search_outcomes` event per search (SAFE-1): counts of
    planned / completed / skipped / failed targets and of gaps per public
    reason. Fields are locked in config.SEARCH_OUTCOMES_FIELDS; request_id
    and ip_prefix come from the contextvars. Counts only."""
    log.info("search_outcomes", tool="search", **outcome_counts(run))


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
    include_coverage: Annotated[
        bool,
        Field(
            default=False,
            description=(
                "Set true to add pagination.coverage: one entry per searched "
                "table and channel with its status (completed, skipped or "
                "failed), hit count, and for a gap the reason and what to do "
                "next. Always included when `collections` is passed."
            ),
        ),
    ] = False,
) -> SearchEnvelope:
    """Cross-database FTS search (SEARCH-01..06, D4-15 / D4-19, SRCH-1, SRCH-2).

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

    # SRCH-2: a collection search always reports coverage (even with an
    # explicit include_coverage=false); a database or default search reports
    # it only on request, so legacy responses keep their exact shape.
    want_coverage = include_coverage or plan.selector is Selector.COLLECTIONS

    # Step 4: discovery — ONE summary per database the plan touches (#6b / #9
    # request-scoped memoization; a database outside the plan is never
    # contacted). The same snapshot feeds resolution and the Step 9
    # post-filter. A summary that cannot be read is None: that database's
    # targets are skipped, the others still run.
    discovery_start = time.perf_counter()
    summaries = await _discover(plan.databases)

    # Step 5: resolution (PUB-1) — each planned target is executable or closed.
    # Nothing is dropped: `resolved` has one entry per planned target.
    resolved = resolve_plan(plan, summaries)
    log_closed_targets(resolved)
    # Legacy dispatch order (alphabetical DB, upstream table order, records
    # then passages) — deterministic round-robin slots on legacy/bm25 and RRF
    # tie-break stability on bm25_rrf (D4-05 / issue #12 Phase 2).
    order = dispatch_order(resolved, summaries)
    discovery_ms = int((time.perf_counter() - discovery_start) * 1000)

    # Step 6: FTS5 escape (D4-08 / issue #12). This is the SOLE escape
    # call-site in the handler — the executor passes the escaped string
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

    # Step 7: concurrent dispatch (D4-05 / D4-06). Per-target fetch quota
    # equals `limit` per D4-05; record and passage targets share one
    # semaphore and one fan-out budget. `run.outcomes` has exactly one entry
    # per planned target — completed, skipped or failed — and every merged
    # row keeps its plan target.
    # PERF-1: the search is admitted as a whole first (one permit per
    # dispatchable target); a search that cannot be admitted in time fails
    # here, explicitly, having dispatched nothing.
    fan_out_start = time.perf_counter()
    run = await _dispatch(escaped, resolved, order, limit)
    fan_out_ms = int((time.perf_counter() - fan_out_start) * 1000) if order else 0
    if run is None:
        _log_timing(discovery_ms, fan_out_ms, 0)
        raise_search_shed()
    _log_outcomes(run)

    # Step 8: no target completed (SRCH-2) — an error, never a successful
    # empty list (which would read as "no matches" when nothing was
    # searched). D4-09 case (c): when every DISPATCHED target answered 400
    # the query itself is at fault → invalid_query (defensive: escaping makes
    # this unreachable in production). A timed-out or cancelled target has no
    # status, so a timeout can never be promoted to invalid_query. Anything
    # else — 5xx, transport, timeout, mixed, or nothing dispatched at all
    # (every target skipped) → upstream_unavailable.
    if not run.completed:
        _log_timing(discovery_ms, fan_out_ms, 0)
        dispatched = [o for o in run.outcomes if o.status is TargetStatus.FAILED]
        if dispatched and all(o.http_status == 400 for o in dispatched):
            raise_invalid_query()
        raise_search_unavailable()

    # Step 9: D4-13 defense-in-depth post-filter — re-check each returned row's
    # (db, table) against the public tables of the SAME discovery snapshot
    # (#6b / #9: no additional get_database calls).
    post_filter_start = time.perf_counter()
    surfaces = {
        db: public_surface(db, summary) for db, summary in summaries.items() if summary is not None
    }
    discovery_visible = {db: set(surface) for db, surface in surfaces.items()}
    hits = [
        hit
        for hit in run.hits
        if hit.row["table"] in discovery_visible.get(hit.row["database"], ())
    ]
    post_filter_ms = int((time.perf_counter() - post_filter_start) * 1000)
    _log_timing(discovery_ms, fan_out_ms, post_filter_ms)

    # Step 10: emit via the multi-DB provenance factory (D4-16). database=None,
    # table=None, license=LICENSE_MIXED — set inside the factory.
    # `failed_tables` counts every planned target that did not complete,
    # skips included; `upstream_total_hits` holds completed, publicly named
    # targets with a known count.
    return Envelope.for_search_results(
        rows=_emit_rows(hits[:limit], plan, coverage=want_coverage, surfaces=surfaces),
        upstream_total_hits=run.upstream_total_hits,
        failed_tables=len(run.gaps),
        coverage=build_coverage(plan, run) if want_coverage else None,
    )


def _log_timing(discovery_ms: int, fan_out_ms: int, post_filter_ms: int) -> None:
    """#6a / #8: search sub-timings as a separate event so the tool_call
    schema test stays independent (same pattern as SESSION_START_FIELDS).
    request_id / ip_prefix are inherited from contextvars bound by
    RequestIdMiddleware. INJ-05: no query string bound."""
    log.info(
        "search_timing",
        tool="search",
        discovery_ms=discovery_ms,
        fan_out_ms=fan_out_ms,
        post_filter_ms=post_filter_ms,
    )
