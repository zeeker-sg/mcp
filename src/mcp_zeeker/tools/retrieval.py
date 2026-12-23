"""
Retrieval tool handlers — query_table (registered) and fetch (unregistered stub).

D-01: Per-domain grouping. Both retrieval handlers live in this module — never
split into per-tool files (cross-`tools/` imports are a smell; see 03-PATTERNS.md).

D3-08: Validation order — _resolve_table → _visible_columns → per-field
unknown_column checks (filter / sort / columns) → compile_filters →
DatasetteClient.get_table_rows → row reshape → Envelope.for_rows.
NEVER add a separate HIDDEN_COLUMNS pre-check before _visible_columns; the
counter-patch test in tests/tools/test_retrieval_side_channel.py detects
separate code paths via raise_unknown_column invocation counts.

D3-09 / INJ-05: NO ToolError message or log line interpolates a user-supplied
filter VALUE. Every error string in this module is either a fixed literal or
echoes only request identifiers ({database}, {table}, {column}) — never the
value field of a Filter clause.

Slice B (Plan 03-03 ships here): query_table is feature-complete for QUERY-01..10.
- Heavy-column projection: callers can list HEAVY_COLUMNS in `columns=[...]`;
  those columns surface ONLY under the `retrieved_content` key on each row
  (D3-05 / D3-19). Default (`columns=None`) emits the light set and no
  `retrieved_content` key is present.
- qhash cursors (D3-03): the handler computes `canonical_shape_str(...)` after
  the visibility checks and BEFORE the upstream call. If `cursor is not None`,
  `decode_cursor(cursor, canonical_shape)` raises ToolError(`invalid_cursor`)
  on malformed / shape-mismatched cursors — no upstream request is issued in
  either failure path. On success the wrapped `_next` token flows to upstream
  via the `_next` param.
- The two Plan 03-02 scope-boundary raises ("cursor not yet supported on this
  slice" / "heavy column projection not yet supported on this slice") and
  their grep-discoverable cleanup markers have been removed entirely.

Phase 6 / Plan 06-02:
- query_table row reshape attaches `_policy` INSIDE `retrieved_content` when
  heavy is requested (D6-13/14/15) AND a per-row `citation` at row top level
  (D6-05/06/07/08). `_policy` reads `config.CONTENT_POLICIES.get((db, table))`
  with a D6-15 fallback that synthesizes the policy from the envelope license.
- fetch attaches per-row `citation` at row top level; no `_policy` — fetch
  strips HEAVY_COLUMNS at column-projection time so `retrieved_content` is
  never present (D6-14 — _policy lives ONLY adjacent to heavy text).
- Both handlers capture `retrieved_at_for_call` ONCE so every row in a single
  response shares the same timestamp (D6-09 single-timestamp-per-tool-call).
"""

from __future__ import annotations

from typing import Annotated

import structlog
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BeforeValidator, Field

from mcp_zeeker import config
from mcp_zeeker.core import fragment_join  # Phase 5 / D5-01 — sole delegation point
from mcp_zeeker.core.catalog import Operation
from mcp_zeeker.core.citation import (
    citation_input_columns,
    citation_locator_column,
    citation_locator_missing,
    fragment_citation,
    fragment_pinpoint_column,
    is_fragment_route,
    locator_url_usable,
    placeholder_columns,
    synthesize_citation,
)
from mcp_zeeker.core.config_lookup import PublicTable, public_table, url_column_for
from mcp_zeeker.core.cursor import (
    canonical_shape_str,
    decode_cursor,
    decode_keyset_cursor,  # Phase 5 / D5-07 — keyset variant on join path
    encode_cursor,
    encode_keyset_cursor,  # Phase 5 / D5-07 — keyset variant on join path
)
from mcp_zeeker.core.datasette_client import DatasetteClient, UpstreamCallFailed
from mcp_zeeker.core.envelope import Envelope, Pagination
from mcp_zeeker.core.errors import raise_upstream_unavailable
from mcp_zeeker.core.filter_compiler import Filter, compile_filters
from mcp_zeeker.core.metadata_cache import MetadataCache
from mcp_zeeker.core.middleware.retrieved_at import get_tool_started_at
from mcp_zeeker.core.upstream_answer import answer_rows, answer_shows_more
from mcp_zeeker.core.visibility import (
    _get_database_summary,
    _resolve_table,
    _visible_columns,
    raise_not_found,
    raise_uncitable_fragment_query,
    raise_unknown_column,
    raise_unknown_table,
    raise_unsupported_table_for_fetch,
)
from mcp_zeeker.server import mcp
from mcp_zeeker.tools._param_coercion import _coerce_json_list

log = structlog.get_logger()


async def _public_view(database: str, table: str) -> PublicTable | None:
    """The resolver's view of an already-resolved table (PUB-1). Reads the
    same cached summary `_resolve_table` / `_visible_columns` read."""
    summary = await _get_database_summary(database)
    return public_table(database, table, summary)


# R07: a returned principle's companion fields — its provenance and caution.
_PRINCIPLE_CONTEXT: tuple[str, ...] = ("source", "caution")


def _principle_context_columns(database: str, table: str, heavy: list[str]) -> tuple[str, ...]:
    """The companion columns every returned `key_principle` must carry, or ()
    when this call returns no principle."""
    if (database, table) == ("zeeker-judgements", "citation_principles") and (
        "key_principle" in heavy
    ):
        return _PRINCIPLE_CONTEXT
    return ()


def _window_settled(result: dict, returned: int) -> bool:
    """True when a table-rows answer shows it returned EVERY matching row: a
    `filtered_table_rows_count` that is an integer equal to the rows returned,
    no continuation and no truncation (R03; third review for the truncation
    flag). Only presence and counts are read."""
    count = result.get("filtered_table_rows_count")
    return (
        isinstance(count, int)
        and not isinstance(count, bool)
        and count == returned
        and not answer_shows_more(result, returned)
    )


def _blank(value: object) -> bool:
    """True unless `value` is a non-blank string (R07: a companion is text)."""
    return not isinstance(value, str) or not value.strip()


def _page_marked_incomplete(result: dict) -> bool:
    """True when `query_table` will itself tell the caller the page is not the
    whole answer: it encodes a cursor from a truthy `next` and passes a truthy
    `truncated` through. Mirrors those two reads exactly."""
    return bool(result.get("next")) or bool(result.get("truncated", False))


# D3-16: Tool description text. MUST end with config.TOOL_TRAILER (INJ-01 /
# ANNO-02) and mention the rate-limit literal "20/burst, 60/minute, 5000/day"
# (ANNO-03) and case-insensitivity of LIKE-family ops (QUERY-10).
_QUERY_TABLE_DESCRIPTION = (
    "Retrieve rows from a Singapore legal table on data.zeeker.sg with filters, sort, "
    "pagination, and an explicit column allow-list. Default columns are the table's "
    "light set; heavy text columns return under 'retrieved_content' when explicitly "
    "requested. SQLite LIKE 'contains'/'startswith'/'endswith' is case-insensitive for "
    "ASCII. "
    # Phase 5 D5-09 — fragment-join note. Inserted BEFORE TOOL_TRAILER so the
    # injection-resistance trailer INJ-01 / ANNO-02 remains the LAST sentence.
    "On *_fragments tables, an `exact` filter on the parent's URL column triggers a "
    "transparent join — fragments are returned sorted by paragraph order with `limit` "
    "capped at 100 per call. "
    "Rate limits: 20/burst, 60/minute, 5000/day per IP. " + config.TOOL_TRAILER
)


@mcp.tool(
    name="query_table",
    description=_QUERY_TABLE_DESCRIPTION,
    annotations=ToolAnnotations(
        read_only_hint=True,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def query_table(
    database: Annotated[str, Field(description="Database name (e.g. 'zeeker-judgements')")],
    table: Annotated[str, Field(description="Table name (e.g. 'judgments')")],
    filters: Annotated[
        list[Filter] | None,
        BeforeValidator(_coerce_json_list),
        Field(
            default=None,
            description=(
                "List of filter clauses. Each clause has {column, op, value}. "
                "Supported ops: exact, not, contains, startswith, endswith, "
                "gt, gte, lt, lte, in, notin, isnull, notnull. "
                "contains / startswith / endswith are case-insensitive for ASCII."
            ),
        ),
    ] = None,
    sort: Annotated[
        str | None,
        Field(
            default=None,
            description="Column to sort by; prefix with '-' for descending.",
        ),
    ] = None,
    limit: Annotated[
        int,
        Field(
            default=50,
            ge=1,
            le=200,
            description="Max rows to return; default 50, max 200.",
        ),
    ] = 50,
    cursor: Annotated[
        str | None,
        Field(
            default=None,
            description=(
                "Opaque pagination cursor returned in the previous response's "
                "pagination.next_cursor. Reusing a cursor with a different "
                "sort / filters / columns shape returns invalid_cursor."
            ),
        ),
    ] = None,
    columns: Annotated[
        list[str] | None,
        BeforeValidator(_coerce_json_list),
        Field(
            default=None,
            description="Explicit column allow-list; when omitted, returns the table's light set.",
        ),
    ] = None,
) -> Envelope:
    """Slice B — feature-complete query_table (QUERY-01..10).

    Validation order (D3-08):
      0. limit clamp (T-03-09 belt-and-suspenders)
      1. normalize filters (Pydantic Filter coercion for direct callers)
      2. _resolve_table — table-existence gate
      3. _visible_columns — column visibility (single source of truth)
      4. per-field unknown_column checks (filter / sort / columns)
      5. merge column types (config fallback + upstream _zeeker_schemas)
      6. compile_filters → httpx URL params
      7. column partition: light_to_emit vs heavy_to_emit (D3-04 / D3-05)
      8. sort param mapping (_sort / _sort_desc)
      9. canonical_shape_str + cursor decode (D3-03 — short-circuits before
         the upstream table-rows fetch on shape mismatch / malformed token)
     10. DatasetteClient.get_table_rows — single upstream call
     11. row reshape — light at top level, heavy under retrieved_content (D3-05)
     12. encode_cursor on upstream.next + Envelope.for_rows
    """
    # Step 0: belt-and-suspenders limit clamp. Pydantic Field(ge=1, le=200) is
    # the primary gate when FastMCP dispatches via MCP; direct Python callers
    # (unit tests, internal callers) bypass that validation, so re-check here.
    # T-03-09: rejecting limit=201 before issuing any upstream request. The
    # message is a FIXED literal (no f-string interpolation of limit value) —
    # mirrors the D3-09 / INJ-05 discipline used in compile_filters.
    #
    # WR-02 / D3-12 note: `limit` is not a filter clause but `invalid_filter_op`
    # is still the catalog code we emit here. The PRD §12 error-code catalog
    # is LOCKED to six entries (unknown_database, unknown_table, unknown_column,
    # invalid_filter_op, invalid_cursor, unsupported_table_for_fetch, not_found)
    # — extending it requires a planning re-loop, not a code-fix. The catalog
    # extension to `invalid_limit` is deferred to Phase 7 (ERR-02), where the
    # whole catalog gets revisited. Until then, log/metrics consumers grepping
    # on `invalid_filter_op:` should rely on the message suffix
    # ("limit must be between") to disambiguate. The Pydantic Field(ge=1, le=200)
    # gate above is the dominant code path in production; this branch is only
    # reachable from direct Python callers and is intentionally chatty.
    if limit < 1 or limit > config.MAX_QUERY_LIMIT:
        raise ToolError("invalid_filter_op: limit must be between 1 and 200")

    # Step 1: normalize filters. When dispatched via FastMCP, Pydantic has already
    # coerced filters to list[Filter]; when the handler is called directly as a
    # Python function (unit tests, internal callers) the items may still be dicts.
    # Model-validate each entry so the per-field iteration below can rely on
    # attribute access (.column / .op / .value) regardless of call path.
    normalized_filters: list[Filter] = [
        f if isinstance(f, Filter) else Filter.model_validate(f) for f in (filters or [])
    ]

    # Step 2: table-existence gate (D3-08 — single emission via raise_unknown_table)
    await _resolve_table(database, table)
    # PUB-1: the resolver's view of this table (same cached summary — no
    # extra upstream request) supplies the declared light projection and the
    # currently-open operations. A table public only through another
    # operation (e.g. search-only) has no structured-query grant: it fails
    # here exactly like a nonexistent table, before any schema or row work.
    pt = await _public_view(database, table)
    if pt is None or not pt.permits(Operation.STRUCTURED_QUERY):
        raise_unknown_table(database, table)

    # Step 3: column visibility (single source of truth, mirrors _visible_tables)
    visible = await _visible_columns(database, table)

    # Phase 5 (D5-02 / 05-RESEARCH §4.6 / Pitfall 4) — fragment-join visibility
    # exemption. When (db, table) is a fragment table in FRAGMENT_PARENTS, the
    # LLM's filter column is the PARENT table's URL column (e.g., source_url
    # for judgments_fragments) — which is NOT in `visible` for the fragment
    # table. We add it to `allowed_extra_columns` so the per-field loop below
    # accepts it; fragment_join.compile_filter (Step 3.5 below) then rewrites
    # the filter into the internal parent_fk eq parent_pk form. The rewritten
    # filter bypasses the loop because the loop has already run.
    # PUB-1: only while the resolver keeps the parent join open (parent table
    # public and its URL column public) — otherwise the parent URL column is an
    # unknown column on this table like any other.
    fragment_parent_meta = (
        config.FRAGMENT_PARENTS.get(f"{database}.{table}")
        if pt is not None and pt.permits(Operation.PARENT_JOIN)
        else None
    )
    allowed_extra_columns: set[str] = set()
    parent_url_for_qhash: str | None = None  # captured before Step 3.5 rewrite
    if fragment_parent_meta is not None:
        parent_table_for_exempt = fragment_parent_meta["parent_table"]
        parent_url_column = url_column_for(database, parent_table_for_exempt)
        if parent_url_column:
            allowed_extra_columns.add(parent_url_column)
            # Capture the user-supplied URL value for canonical_shape rebuild
            # later (D5-06: qhash binds normalized URL, NOT parent_pk).
            for _f in normalized_filters:
                if _f.column == parent_url_column and _f.op == "exact":
                    parent_url_for_qhash = fragment_join.normalize_url(str(_f.value))
                    break

    # Step 4: per-field unknown_column checks BEFORE compile_filters / upstream calls
    # (D3-07 single-emission identity — counter-patched in test_retrieval_side_channel.py)
    for f in normalized_filters:
        if f.column not in visible and f.column not in allowed_extra_columns:
            raise_unknown_column(database, table, f.column)
    if sort:
        sort_col = sort.lstrip("-")
        if sort_col not in visible:
            raise_unknown_column(database, table, sort_col)
    for col in columns or []:
        if col not in visible:
            raise_unknown_column(database, table, col)

    # Step 3.5 (Phase 5 / D5-01 / D5-04) — fragment-join orchestration.
    # Detect join trigger via (db, table) in FRAGMENT_PARENTS AND exactly-one-eq
    # filter on the parent URL column. If active, fragment_join.compile_filter
    # fires Call 1 (parent lookup) and returns rewritten filters with parent_fk
    # substituted. If inactive (non-fragment table OR no eq-URL filter), returns
    # the original list unchanged (fall-through per D5-03).
    #
    # INJ-05: UpstreamCallFailed from Call 1 maps to the generic
    # upstream_unavailable literal — never echoes httpx/Datasette error text.
    try:
        normalized_filters, _fragment_warning_state = await fragment_join.compile_filter(
            database, table, normalized_filters
        )
    except UpstreamCallFailed:
        raise ToolError("upstream_unavailable: upstream call failed") from None

    # Did fragment_join.compile_filter rewrite the filter list? Detect by
    # presence of the internal parent_fk filter (config-computed, never
    # user-supplied — the rewrite is the sole producer of this filter shape).
    fragment_join_active: bool = (
        fragment_parent_meta is not None
        and parent_url_for_qhash is not None
        and any(
            f.column == fragment_parent_meta["parent_fk"] and f.op == "exact"
            for f in normalized_filters
        )
    )

    # Step 5: merge column types — config fallback overlaid with upstream (D3-08, D2-07)
    column_types_map = await DatasetteClient.current().get_table_column_types(database)
    types_for_table = {
        **config.COLUMN_TYPES.get(f"{database}.{table}", {}),
        **column_types_map.get(table, {}),
    }

    # Step 6: compile filter clauses to httpx URL params (D3-01 / D3-02).
    # On the fragment-join path, `visible_columns` is augmented with the parent
    # URL column (via allowed_extra_columns) — but at this point the
    # user-supplied source_url filter has already been REPLACED with the
    # internal parent_fk filter by fragment_join.compile_filter, so the
    # filter_compiler only sees the parent_fk column. parent_fk is not in
    # `visible` (HIDDEN_COLUMNS strips it), so we need to add it here.
    visible_for_compile = visible | allowed_extra_columns
    if fragment_join_active and fragment_parent_meta is not None:
        visible_for_compile = visible_for_compile | {fragment_parent_meta["parent_fk"]}
    filter_params = compile_filters(
        normalized_filters,
        visible_columns=visible_for_compile,
        column_types=types_for_table,
    )

    # Step 7.5 (Phase 5 / D5-08) — limit re-clamp on the fragment-join path.
    # Pydantic Field(le=200) is the primary gate; this is the belt-and-suspenders
    # tighter cap for fragment tables. Fixed-literal — NO {limit} f-string
    # interpolation (INJ-05).
    if fragment_join_active and limit > 100:
        raise ToolError("invalid_filter_op: limit exceeds fragment-join cap of 100")

    # Step 7: column partition (D3-04 / D3-05). Default (columns is None) emits
    # the configured light set — `retrieved_content` MUST NOT appear on any row.
    # When the caller passes an explicit allow-list, any HEAVY_COLUMNS member is
    # routed into `heavy_to_emit`; the upstream request includes both light and
    # heavy column names so Datasette returns them, and the row-reshape step
    # below puts the heavy values under the `retrieved_content` key.
    if columns is None:
        # PUB-1: the default projection is ALWAYS the table's explicit,
        # reviewed light list — there is no "every visible non-heavy field"
        # fallback any more (a newly exposed upstream column must never reach
        # a default response). WR-03: a heavy column smuggled into the light
        # list still stays out of the row top level (D3-19).
        configured_light = list(pt.decl.light) if pt is not None else []
        light_to_emit = [
            c for c in configured_light if c in visible and c not in config.HEAVY_COLUMNS
        ]
        heavy_to_emit: list[str] = []
    else:
        light_to_emit = [c for c in columns if c not in config.HEAVY_COLUMNS]
        heavy_to_emit = [c for c in columns if c in config.HEAVY_COLUMNS]

    # Keep the stored provenance and warning beside any requested principle,
    # including narrow projections. Never bypass column visibility.
    principle_context = _principle_context_columns(database, table, heavy_to_emit)
    if principle_context:
        # R07: a principle is never returned without both its `source` and
        # its `caution`. A companion column that is not public fails the call
        # before any table-rows request (fixed literal).
        if not set(principle_context) <= visible:
            log.warning("query_table_principle_context_missing", database=database, table=table)
            raise_upstream_unavailable()
        light_to_emit.extend(col for col in principle_context if col not in light_to_emit)

    # Step 7.7 (D6.1-02 / Finding #2): transparent citation-column augmentation.
    # When the caller narrows `columns=` past a template-referenced placeholder
    # column, the synthesized `_citation` rendered as e.g. `"  (, ) — "` because
    # _SafeDict substitutes empty strings for missing placeholders. The fix:
    # silently add the placeholder columns to the upstream SELECT here, then
    # strip them from each row dict in Step 13 AFTER `synthesize_citation`
    # reads them — the agent never sees the augmentation at the row top level.
    #
    # Default-light path (`columns is None`) keeps `added_columns = set()` —
    # the configured light set already includes the citation-template columns
    # for every currently-templated table (verified by tests/test_citation_synthesis.py).
    # Belt-and-suspenders: intersect with `visible` so a template referencing a
    # hidden or unknown column cannot smuggle it into the upstream `_col=`.
    # EVID-1: citation inputs include the declared locator column
    # (config.CITATION_LOCATOR_COLUMNS), fetched even on the default path.
    placeholder_cols = citation_input_columns(database, table)
    if columns is not None:
        caller_cols = set(light_to_emit) | set(heavy_to_emit)
        added_columns: set[str] = (placeholder_cols - caller_cols) & visible
    else:
        added_columns = set()
        locator_col = citation_locator_column(database, table)
        if locator_col is not None and locator_col in visible and locator_col not in light_to_emit:
            added_columns.add(locator_col)
        # EVID-1: a fragment's pinpoint (paragraph number) feeds its citation.
        pinpoint_col = fragment_pinpoint_column(database, table)
        if pinpoint_col in visible and pinpoint_col not in light_to_emit:
            added_columns.add(pinpoint_col)

    # Step 8: build sort param (D3-08, Datasette _sort / _sort_desc mapping)
    #
    # D6.1-03 / Finding #4: when the caller does NOT specify a sort, force a
    # deterministic sort on the upstream request. Several upstream tables (every
    # `sg-gov-newsrooms.*_news` table, as of 2026-05-15) have a per-table default
    # sort configured in Datasette metadata (e.g. `mlaw_news` →
    # `published_date desc`). When `_col=` is sent WITHOUT the implicit
    # sort column, Datasette generates invalid SQL (`SELECT rowid,
    # content_text FROM mlaw_news ORDER BY published_date desc` — but the
    # parser can't compile it cleanly and returns HTTP 400 "Invalid SQL:
    # incomplete input").
    #
    # The original fix used `_sort=rowid` as a uniform override. But several
    # tables are SQLite VIEWS (all `*_fragments` tables, `sglawwatch.headlines`,
    # etc.) — views don't have a `rowid`, and Datasette returns HTTP 500
    # "Cannot sort table by rowid". The fix: use the table's primary key if it
    # has one (works on both physical tables and views). If the table has no
    # primary key, fall back to `rowid` (physical tables only). If neither is
    # available, omit the sort override and let Datasette use its default
    # ordering — the invalid-SQL trap only fires when `_col=` excludes the
    # default-sort column, and tables without a PK are edge cases where
    # accepting Datasette's default is safer than guessing.
    if sort and sort.startswith("-"):
        sort_params: list[tuple[str, str]] = [("_sort_desc", sort.lstrip("-"))]
    elif sort:
        sort_params = [("_sort", sort)]
    else:
        # Look up the table's primary key from the DatabaseSummary cache.
        # The summary was already fetched by _visible_columns above (shared
        # via DatabaseSummaryCache), so this is a cache hit — no extra upstream
        # call. If the cache is unavailable (unit-test direct-call path),
        # fall back to `rowid` which preserves the original behavior.
        default_sort_col = "rowid"
        try:
            summary = await _get_database_summary(database)
            table_summary = next((t for t in summary.tables if t.name == table), None)
            if table_summary is not None and table_summary.primary_keys:
                default_sort_col = table_summary.primary_keys[0]
        except Exception:
            pass  # fall back to rowid
        sort_params = [("_sort", default_sort_col)]

    # Step 9: canonical shape + cursor decode (D3-03). Computed AFTER the
    # visibility checks (so unknown_column on an arbitrary cursored request
    # still surfaces the user-friendly column name) but BEFORE the upstream
    # table-rows call — `decode_cursor` raises ToolError(invalid_cursor) on
    # malformed/shape-mismatched tokens, and we want that rejection to happen
    # without burning an upstream Datasette query. The canonical shape is
    # rebuilt at the end of the request to re-key the next cursor.
    #
    # Phase 5 (D5-05 / D5-06 / RESEARCH §4.3): on the fragment-join path,
    # qhash binds the NORMALIZED USER URL (NOT the resolved parent_pk), so
    # continuation calls across the ParentPKCache TTL still match shape after
    # the parent_pk re-resolves. Build a synthetic filter list that puts the
    # normalized-URL filter back in place of the rewritten parent_fk filter
    # for canonical_shape purposes only — the upstream Call 2 still uses
    # parent_fk via the rewritten filter list above.
    datasette_next: str | None = None
    if fragment_join_active and fragment_parent_meta is not None:
        parent_url_col_for_shape = url_column_for(database, fragment_parent_meta["parent_table"])
        synthetic_filters_for_qhash: list[Filter] = [
            Filter(
                column=parent_url_col_for_shape,
                op="exact",
                value=parent_url_for_qhash,
            ),
            *[
                f
                for f in normalized_filters
                if not (f.column == fragment_parent_meta["parent_fk"] and f.op == "exact")
            ],
        ]
        canonical_shape = canonical_shape_str(
            database, table, None, synthetic_filters_for_qhash, columns
        )
        if cursor is not None:
            # decode_keyset_cursor raises ToolError(invalid_cursor: keyset
            # cursor is malformed) on any decode failure — D5-07 fixed literal,
            # propagate untouched.
            last_order_by_value, last_id_suffix = decode_keyset_cursor(cursor, canonical_shape)
            # CR-01 fix: cursor encodes only the suffix (parent_pk-stripped);
            # reconstruct the full id by prepending the resolved parent_pk
            # from the rewritten normalized_filters (synthetic parent_fk eq
            # filter that compile_filter produced). Symmetric with the encode
            # site strip — FRAG-02 / D5-06 preserved: the parent_pk substring
            # never appears in the LLM-visible cursor token.
            _parent_pk_for_reconstruct = next(
                (
                    str(f.value)
                    for f in normalized_filters
                    if fragment_parent_meta is not None
                    and f.column == fragment_parent_meta["parent_fk"]
                    and f.op == "exact"
                ),
                None,
            )
            if _parent_pk_for_reconstruct is None:
                # Defensive: cursor decoded successfully but the rewritten
                # filter is gone (e.g., negative cache hit after the user's
                # original URL re-resolved to no-match across a TTL boundary).
                # Reject with the locked-catalog message — the user's cursor
                # was tied to a parent that no longer matches.
                raise ToolError("invalid_cursor: cursor does not match current request shape")
            last_id = f"{_parent_pk_for_reconstruct}_{last_id_suffix}"
            datasette_next = f"{last_order_by_value},{last_id}"
    else:
        canonical_shape = canonical_shape_str(database, table, sort, normalized_filters, columns)
        if cursor is not None:
            # decode_cursor raises ToolError(invalid_cursor: ...) on any failure;
            # propagate untouched — the fixed-literal message is the contract.
            datasette_next = decode_cursor(cursor, canonical_shape)

    # R01: a parent URL that matched no parent (compile_filter dropped every
    # filter) is an empty page — never an unfiltered read of the fragments.
    # Placed after the cursor decode (verifier V1): the miss is still a
    # validated call, so an undecodable cursor stays `invalid_cursor`.
    if fragment_parent_meta is not None and parent_url_for_qhash is not None:
        if not normalized_filters:
            return Envelope.for_rows(
                database=database,
                table=table,
                rows=[],
                pagination=Pagination(next_cursor=None, truncated=False),
            )

    # Step 9.5 (EVID-1): a fragment row is cited through its parent's source
    # locator — the URL the caller's exact parent filter matched. Without
    # that join no row of a fragment table can be cited, so the call fails
    # before the table-rows request (fixed literal). A parent URL that
    # matched no parent already returned an empty page (just above, R01).
    fragment_parent_locator: str | None = None
    if is_fragment_route(database, table):
        if fragment_join_active and fragment_parent_meta is not None:
            # The URL the parent table itself holds (cached by the join), not
            # the caller's string — a variant may normalize to the same parent.
            parent_url_col = url_column_for(database, fragment_parent_meta["parent_table"])
            raw_parent_url = next(
                (
                    str(f.value)
                    for f in (
                        f if isinstance(f, Filter) else Filter.model_validate(f)
                        for f in (filters or [])
                    )
                    if f.column == parent_url_col and f.op == "exact"
                ),
                None,
            )
            if raw_parent_url is not None:
                fragment_parent_locator = fragment_join.ParentPKCache.current().parent_locator(
                    database, fragment_parent_meta["parent_table"], raw_parent_url
                )
        if fragment_join_active and not locator_url_usable(fragment_parent_locator):
            # Joined, but the parent's locator is unknown or not a usable
            # link (the same check as a record row's own locator): fail closed.
            log.warning("query_table_uncitable_fragment", database=database, table=table)
            raise_upstream_unavailable()
        if not locator_url_usable(fragment_parent_locator):
            log.warning("query_table_uncitable_fragment", database=database, table=table)
            raise_uncitable_fragment_query()

    # Step 10: compose Datasette params; _shape=objects is prepended by get_table_rows.
    # upstream_cols = light + heavy so Datasette returns every column we plan to
    # emit (heavy values get re-keyed under retrieved_content in step 11).
    # D6.1-02: append augmented placeholder columns to the upstream _col= list
    # so Datasette returns them for synthesize_citation; deterministic ordering
    # (`sorted(added_columns)`) keeps params stable for test snapshots.
    upstream_cols = [*light_to_emit, *heavy_to_emit, *sorted(added_columns)]
    params: list[tuple[str, str]] = [
        *filter_params,
        *sort_params,
        *[("_col", c) for c in upstream_cols],
        ("_size", str(limit)),
    ]
    # Phase 5 (RESEARCH §4.4 / Pitfall 2): inject _nocount=1 on the fragment-join
    # path. judgments_fragments is the largest table (~957 fragments / parent);
    # without this flag Datasette's implicit COUNT(*) over the filtered subquery
    # exceeds sql_time_limit_ms and returns HTTP 400 SQL Interrupted. Harmless
    # on the smaller fragment tables. filtered_table_rows_count goes null in the
    # response but `truncated` still surfaces honestly (FRAG-04).
    if fragment_join_active:
        params.append(("_nocount", "1"))
    if datasette_next is not None:
        params.append(("_next", datasette_next))

    # Step 11: bind contextvars logging (OBS-03/04). NEVER bind filter values (INJ-05).
    log.debug(
        "query_table_invoked",
        database=database,
        table=table,
        filter_count=len(normalized_filters),
    )

    # Step 12: upstream call (D-16 retry-once-with-jitter inherited from
    # _request_with_retry). On failure, surface the generic upstream_unavailable
    # ToolError — never echo the underlying httpx/Datasette error text (INJ-05).
    try:
        result = await DatasetteClient.current().get_table_rows(database, table, params)
    except UpstreamCallFailed:
        raise ToolError("upstream_unavailable: upstream call failed") from None

    # Step 13: reshape rows (D3-05 / Phase 6 D6-05/06/07/08 + D6-13/14/15).
    # Light columns stay at the top level; heavy columns are re-keyed under
    # `retrieved_content`. The `retrieved_content` key appears ONLY when
    # heavy_to_emit is non-empty — default-light responses MUST NOT carry a
    # retrieved_content key (D3-19 snapshot contract). rowid never appears at
    # top level because it is never in light_to_emit.
    #
    # Phase 6 / Plan 06-02:
    #   * Per-row `citation` is attached at row top level for every row,
    #     regardless of heavy projection (D6-05/06/07/08).
    #   * When heavy_to_emit is non-empty, `_policy` is attached INSIDE
    #     retrieved_content (D6-13 / D6-14 — _policy lives only adjacent to
    #     heavy text). config.CONTENT_POLICIES.get((database, table)) supplies
    #     the operator-authored policy; if the key is absent, the D6-15
    #     fallback minimal policy `{source, license, license_url, redistribution}`
    #     is synthesized from the envelope license. The HEAVY_COLUMNS frozenset
    #     was extended with `_policy` in Plan 06-01 so the existing
    #     `set(retrieved_content) ⊆ HEAVY_COLUMNS` snapshot contract holds.
    #   * retrieved_at_for_call is captured ONCE here at the start of the
    #     reshape so every row in this response shares the same instant
    #     (D6-09 single-timestamp-per-tool-call).
    retrieved_at_for_call = get_tool_started_at()
    # SRCH-2: an HTTP 200 error payload or wrong-shaped body is an upstream
    # failure, never a successful empty page.
    upstream_rows = answer_rows(result)
    if upstream_rows is None:
        raise ToolError("upstream_unavailable: upstream call failed")
    # Third review (verifier): a first page with no continuation token and no
    # truncation is returned to the caller as the WHOLE answer (`next_cursor`
    # null, `truncated` false). A row count above the rows returned
    # contradicts that, so the page is an upstream failure (fixed literal;
    # identifiers only in the log). Not on a continuation page, where the
    # count is the whole filtered set and zero rows is an ordinary last page;
    # not when the caller is told the page is incomplete anyway (a cursor or
    # `truncated: true`), which is unchanged. A null count (Datasette's count query timed out,
    # or `_nocount` on the passage route) says nothing.
    if (
        datasette_next is None
        and not _page_marked_incomplete(result)
        and answer_shows_more(result, len(upstream_rows))
    ):
        log.warning("query_table_inconsistent_answer", database=database, table=table)
        raise_upstream_unavailable()
    # EVID-1: a row that cannot be cited fails the whole call explicitly —
    # never a timestamp-only citation, never a silently dropped row. Fixed
    # literal; the log binds identifiers only (INJ-05).
    # R04: the guard reads the same public field values the citation is
    # rendered from — a locator upstream returns for a hidden or undeclared
    # column never makes a row citable.
    public_rows = [{k: v for k, v in r.items() if k in visible} for r in upstream_rows]
    if any(citation_locator_missing(database, table, r) for r in public_rows):
        log.warning("query_table_uncitable_row", database=database, table=table)
        raise_upstream_unavailable()
    # R07: every returned principle carries a present, non-blank `source` and
    # `caution`; a row missing either fails the call (fixed literal).
    if principle_context and any(
        _blank(r.get(col)) for r in upstream_rows for col in principle_context
    ):
        log.warning("query_table_principle_context_missing", database=database, table=table)
        raise_upstream_unavailable()
    reshaped: list[dict] = []
    for upstream_row, public_row in zip(upstream_rows, public_rows, strict=True):
        row: dict = {c: upstream_row[c] for c in light_to_emit if c in upstream_row}
        if heavy_to_emit:
            retrieved = {c: upstream_row[c] for c in heavy_to_emit if c in upstream_row}
            # D6-13 / D6-14: attach per-(db, table) policy adjacent to heavy text.
            policy = config.CONTENT_POLICIES.get((database, table))
            if policy is not None:
                retrieved["_policy"] = policy
            else:
                # D6-15 fallback — minimal _policy with envelope license values.
                # Reachable only when (db, table) is not in CONTENT_POLICIES;
                # Probe 3 populated all 14 currently-heavy-emitting tables, so
                # this branch is defensive for future config drift. Same
                # bound-cache fallback discipline as core/envelope.py /
                # tools/discovery.py.
                try:
                    lic_text, lic_url = MetadataCache.current().license_for_sync(database)
                except RuntimeError:
                    lic_text, lic_url = config.LICENSES.get(database, ("", ""))
                retrieved["_policy"] = {
                    "source": database,
                    "license": lic_text,
                    "license_url": lic_url or None,
                    "redistribution": "allowed",
                }
            row["retrieved_content"] = retrieved
        # D6-05/06/07/08: per-row citation always at row top level (not inside
        # retrieved_content) — emitted regardless of heavy projection so the
        # LLM can cite light-projection rows too. Underscore-prefixed key
        # `_citation` avoids collision with upstream columns literally named
        # `citation` (e.g., judgments.citation = "2026 SGDC 136") — same
        # convention as `_policy` (Plan 06-01: HEAVY_COLUMNS += "_policy");
        # `_citation` is THE canonical key documented in core/citation.py.
        # PUB-1: the citation reads public fields only — an upstream that
        # returns undeclared columns cannot smuggle them into `_citation`.
        if fragment_parent_locator is not None:
            # EVID-1: a passage cites its parent's locator and its pinpoint
            # (omitted when blank) — never a bare retrieval timestamp.
            pinpoint_col = fragment_pinpoint_column(database, table)
            row["_citation"] = fragment_citation(
                fragment_parent_locator,
                upstream_row.get(pinpoint_col) if pinpoint_col in visible else None,
            )
        else:
            row["_citation"] = synthesize_citation(
                database,
                table,
                public_row,
                retrieved_at_for_call,
            )
        # D6.1-02: drop placeholder columns we added only for citation
        # substitution — caller did NOT ask for them, agent must not see them
        # at row top level. `synthesize_citation` already read them off
        # `upstream_row` (the raw upstream dict, untouched by this pop).
        for _c in added_columns:
            row.pop(_c, None)
        reshaped.append(row)

    # Step 14: encode next cursor + surface truncation. encode_cursor binds the
    # canonical_shape (digest) to upstream.next so a follow-up request reusing
    # the same sort/filters/columns succeeds — any shape change invalidates.
    # `truncated` flows through honestly from upstream; Phase 5 FRAG-04 wires
    # the consumer side.
    #
    # Phase 5 (D5-05 / D5-06 / RESEARCH §4.3): on the fragment-join path, the
    # upstream `next` token follows Datasette's keyset shape
    # "<last_order_by_value>,<last_id>" — split it and route through the
    # keyset encoder so the cursor payload preserves the (order_by, id)
    # tiebreak that FRAG-03 requires.
    if fragment_join_active and result.get("next"):
        # WR-03 (defensive): Datasette's keyset `next` token is documented as
        # "<order_by_value>,<id>"; if upstream ever returns a single-segment
        # token (e.g., a future Datasette wire-format change), `split(",", 1)`
        # would raise ValueError on unpack. Drop the next_cursor in that case
        # — the LLM gets a single-page response, FRAG-04 truncated still
        # surfaces honestly via the separate flag.
        _parts = result["next"].split(",", 1)
        if len(_parts) != 2:
            log.warning(
                "fragment_keyset_next_token_malformed",
                database=database,
                table=table,
            )
            next_cursor = None
        else:
            _last_ord, _last_id = _parts
            # CR-01 fix: STRIP the `f"{parent_pk}_"` prefix from `_last_id`
            # before encoding. Production fragment IDs follow the pattern
            # `<parent_pk>_<suffix>` (zero-padded ordinal for judgments,
            # section number for sglawwatch, `chunk_<seq>` for pdpc — all
            # 3 patterns verified). Leaving parent_pk in the encoded cursor
            # leaks it via trivially-reversible base64 (FRAG-02 / D5-06).
            # parent_pk is sourced from the rewritten `normalized_filters`
            # — the synthetic Filter(parent_fk, "exact", parent_pk) that
            # `fragment_join.compile_filter` produced. Re-resolved on the
            # decode side from the same source.
            _parent_pk_for_strip = next(
                (
                    str(f.value)
                    for f in normalized_filters
                    if fragment_parent_meta is not None
                    and f.column == fragment_parent_meta["parent_fk"]
                    and f.op == "exact"
                ),
                None,
            )
            if _parent_pk_for_strip is not None and _last_id.startswith(f"{_parent_pk_for_strip}_"):
                _suffix = _last_id[len(_parent_pk_for_strip) + 1 :]
            else:
                # Defensive: the prefix MUST be present for the 3 current
                # fragment tables; if a future table breaks the convention,
                # drop the next_cursor rather than leak the full id.
                log.warning(
                    "fragment_keyset_id_prefix_missing",
                    database=database,
                    table=table,
                )
                _suffix = None
            if _suffix is None:
                next_cursor = None
            else:
                next_cursor = encode_keyset_cursor(canonical_shape, _last_ord, _suffix)
    elif result.get("next"):
        next_cursor = encode_cursor(canonical_shape, result["next"])
    else:
        next_cursor = None
    truncated = bool(result.get("truncated", False))

    # Step 15: emit via Envelope.for_rows with the populated Pagination.
    return Envelope.for_rows(
        database=database,
        table=table,
        rows=reshaped,
        pagination=Pagination(next_cursor=next_cursor, truncated=truncated),
    )


# D3-16: fetch tool description. MUST end with config.TOOL_TRAILER (INJ-01 /
# ANNO-02) and mention the rate-limit literal (ANNO-03). Plan 03-04 ships this
# verbatim — exact-match discipline + "no normalization" wording satisfies the
# acceptance grep (`'exact string equality' in desc.lower()` OR `'no normalization'`).
_FETCH_DESCRIPTION = (
    "Fetch a single row by its URL from a URL-keyed table on data.zeeker.sg. "
    "URL match is exact string equality (no normalization). Returns non-heavy, "
    "non-fragment columns only; use query_table on the matching *_fragments "
    "table for paragraph-level content. Rate limits: 20/burst, 60/minute, "
    "5000/day per IP. " + config.TOOL_TRAILER
)


@mcp.tool(
    name="fetch",
    description=_FETCH_DESCRIPTION,
    annotations=ToolAnnotations(
        read_only_hint=True,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def fetch(
    database: Annotated[str, Field(description="Database name")],
    table: Annotated[str, Field(description="Table name (must be URL-keyed)")],
    url: Annotated[
        str,
        Field(
            description=(
                "Exact URL to look up. No silent normalization — "
                "'?utm=...' is treated as a different URL and will not match."
            )
        ),
    ],
) -> Envelope:
    """Fetch a single row by exact URL match (D3-13 / D3-14 / D3-15 / D3-16).

    Validation order (D3-14):
      1. _resolve_table — unknown_database / unknown_table (shared with query_table).
      2. url_column_for(database, table) — None means table is not URL-keyed
         → raise_unsupported_table_for_fetch (FETCH-04). NO upstream call.
      3. Datasette query: `?<url_col>__exact=<url>&_size=2` — `_size=2` lets
         us detect multi-match without fetching the whole result set.
      4. len(rows) == 0 → raise_not_found (FETCH-05). The URL is NOT a param
         to raise_not_found (INJ-05) — error message is a fixed literal.
      5. Column projection: emit_cols = (visible - HEAVY_COLUMNS) - {parent_fk}.
         `visible` already excludes hidden columns (HIDDEN_COLUMNS["*"], e.g. `id`).
         For fragment tables (currently unreachable via fetch because none are in
         URL_COLUMNS), the parent_fk would also be stripped — defensive coverage.
      6. len(rows) > 1 → log.warning("fetch_ambiguous_url", database=..., table=...,
         match_count=...). URL is NEVER bound (INJ-05). On a table whose URL
         is a declared unique key the call then fails (R03, invalid_query);
         elsewhere the FIRST row is returned. A row whose stored URL is not
         exactly `url` is upstream_unavailable (R03), and so is a unique-URL
         answer whose stray rows may have hidden another exact match.
      7. Reshape row to emit_cols (sorted) and wrap in Envelope.for_rows — no
         pagination (single-row response).
    """
    # Step 1: shared table-existence gate (D2-15 — hidden + nonexistent share
    # one emission point, counter-patched in 03-02).
    await _resolve_table(database, table)

    # Step 2: URL_COLUMNS lookup. Single call-site for the URL_COLUMNS dict
    # (Plan 03-04 / D2-10 mirror discipline). None → table is not URL-keyed,
    # raise BEFORE issuing any table-row upstream call (FETCH-04).
    # PUB-1: fetch is open only while the resolver permits it (the declared
    # URL column is public right now). Otherwise the fixed unsupported error.
    pt = await _public_view(database, table)
    url_col = url_column_for(database, table)
    if url_col is None or pt is None or not pt.permits(Operation.URL_FETCH):
        raise_unsupported_table_for_fetch(database, table)

    # Step 3: exact-match upstream query. `_size=2` is the multi-match detector;
    # we never need more than 2 rows to distinguish "single" / "ambiguous".
    # INJ-05 compliance — build the Datasette param key via string concatenation
    # (NOT f-string interpolation of `url_col`). The column name is config-sourced
    # so the literal pattern is safe, but mirrors fragment_join's discipline so
    # the Phase 5 INJ-05 grep over retrieval.py stays clean (the grep flags any
    # f-string starting with `{url` regardless of whether the substitution is a
    # column name or a URL value — concatenation sidesteps the false positive).
    params: list[tuple[str, str]] = [(url_col + "__exact", url), ("_size", "2")]
    try:
        result = await DatasetteClient.current().get_table_rows(database, table, params)
    except UpstreamCallFailed:
        raise ToolError("upstream_unavailable: upstream call failed") from None

    # SRCH-2: an HTTP 200 error payload or wrong-shaped body is an upstream
    # failure, never `not_found`.
    rows = answer_rows(result)
    if rows is None:
        raise ToolError("upstream_unavailable: upstream call failed")

    # Step 4: zero rows → not_found (FETCH-05 / INJ-05). raise_not_found takes
    # ONLY (database, table) — the URL is NOT an argument. The threat-model
    # grep (T-03-15) enforces this from the visibility-helper side.
    # Third review: `not_found` is a claim that no record has this URL, so the
    # answer must not say otherwise. Zero rows with a positive count, a
    # continuation token or the truncation flag is an upstream failure (fixed
    # literal; the log binds identifiers only). A null count says nothing.
    if not rows:
        if answer_shows_more(result, 0):
            log.warning("fetch_inconsistent_answer", database=database, table=table)
            raise_upstream_unavailable()
        raise_not_found(database, table)

    # Step 5: compute the emit column set. `visible` is _visible_columns() which
    # ALREADY excludes hidden columns (HIDDEN_COLUMNS["*"], e.g. `id`). Drop
    # HEAVY_COLUMNS (FETCH-03 "non-heavy"); also drop the fragment FK if this
    # table is a fragment-parent key in FRAGMENT_PARENTS (defensive — no
    # currently-URL-keyed table is a fragments table, so this is a no-op for
    # production config but guards against future config drift).
    visible = await _visible_columns(database, table)
    fk_to_exclude: set[str] = set()
    fragment_meta = config.FRAGMENT_PARENTS.get(f"{database}.{table}")
    if fragment_meta is not None:
        fk_to_exclude.add(fragment_meta["parent_fk"])
    emit_cols = (visible - config.HEAVY_COLUMNS) - fk_to_exclude

    # Step 6: multi-match path. Emit a structured WARNING — bind ONLY identifier
    # parameters and the match count. Never bind `url` (INJ-05 / T-03-16). The
    # threat-model grep enforces absence of `url=` on the fetch_ambiguous_url
    # log line.
    # R03: only a row whose stored URL is exactly the requested one is "the
    # record at this URL". A row at another URL is a wrong upstream answer:
    # never served and never counted as a match. No exact match at all fails
    # the call (fixed literal; the caller's URL is never echoed).
    returned = len(rows)
    rows = [r for r in rows if r.get(url_col) == url]
    if len(rows) != returned:
        # Counts and validated names only (config.FETCH_STRAY_ROWS_FIELDS):
        # never the requested or the stray URL.
        log.warning(
            "fetch_stray_rows",
            tool="fetch",
            database=database,
            table=table,
            returned_rows=returned,
            matched_rows=len(rows),
            stray_rows=returned - len(rows),
        )
    if not rows:
        log.warning("fetch_url_mismatch", database=database, table=table)
        raise_upstream_unavailable()
    # R03 (verifier V1): stray rows took slots of the two-row window. Unless the
    # answer shows nothing else matched (a valid count equal to the rows it
    # returned, no continuation), another record may be stored at exactly this
    # URL, so a declared-unique lookup cannot be answered from it.
    if pt.decl.unique_url and len(rows) != returned and not _window_settled(result, returned):
        log.warning("fetch_url_mismatch", database=database, table=table)
        raise_upstream_unavailable()
    # Third review: one record at exactly this URL is "the" record only when
    # the same answer does not say further rows match. A count above the rows
    # returned, a continuation token or the truncation flag says so, and the
    # lookup fails (fixed literal; identifiers only in the log). A null count
    # is Datasette's own count query timing out and says nothing, so one row
    # of a two-row window with no token is a complete answer. Two rows at this
    # URL keep the ambiguity error below.
    if pt.decl.unique_url and len(rows) == 1 and answer_shows_more(result, returned):
        log.warning("fetch_inconsistent_answer", database=database, table=table)
        raise_upstream_unavailable()
    if len(rows) > 1:
        log.warning(
            "fetch_ambiguous_url",
            database=database,
            table=table,
            match_count=len(rows),
        )
        # R03: where the URL is advertised as a unique key, an ambiguous URL
        # fails instead of silently returning the first record. Other
        # URL-keyed tables keep the legacy first-row answer.
        if pt.decl.unique_url:
            raise ToolError(
                "invalid_query: more than one record has this URL; "
                "read them with query_table using an exact filter on the table's URL column"
            )

    # Step 7: reshape the first row into a single emit_cols-keyed dict.
    # `sorted(emit_cols)` gives deterministic key order — useful for snapshot
    # tests. Skip columns that are absent from the upstream response (sparse
    # row fields cope gracefully).
    #
    # Phase 6 / D6-05/06/07/08: attach per-row `citation` at row top level.
    # fetch strips HEAVY_COLUMNS at Step 5 (emit_cols = visible - HEAVY_COLUMNS
    # - fk_to_exclude), so retrieved_content / _policy are not present on this
    # path (D6-14 — _policy lives ONLY inside retrieved_content).
    first = rows[0]
    # EVID-1: never emit a row without its source locator (fixed literal; the
    # log binds identifiers only — INJ-05).
    # R04: guard and citation read the same public fields.
    first_public = {k: v for k, v in first.items() if k in visible}
    if citation_locator_missing(database, table, first_public):
        log.warning("fetch_uncitable_row", database=database, table=table)
        raise_upstream_unavailable()
    row_dict = {c: first[c] for c in sorted(emit_cols) if c in first}
    # `_citation` underscore prefix avoids collision with upstream `citation`
    # columns (e.g., judgments.citation). See core/citation.py docstring.
    # `synthesize_citation` reads from `first` (the raw upstream row, NOT
    # `row_dict`) so it sees every column upstream returned — including any
    # citation-template placeholder column that emit_cols may not include.
    # PUB-1: public fields only (upstream returns every column on this path).
    row_dict["_citation"] = synthesize_citation(
        database, table, first_public, get_tool_started_at()
    )

    # D6.1-02 / Finding #2: defense-in-depth strip. `fetch` has no `columns=`
    # parameter — it always emits `emit_cols = (visible - HEAVY_COLUMNS) -
    # fk_to_exclude`. CITATION_TEMPLATES placeholders for currently-templated
    # URL-keyed tables (judgments, enforcement_decisions, *_news, etc.) are
    # ALWAYS subsets of LIGHT_COLUMNS, so under current config the strip is a
    # no-op — `row_dict` already contains only emit_cols. The pop is kept as
    # symmetry with the query_table augmentation path and as a guard against
    # future config drift (e.g., a template referencing a column added to
    # HEAVY_COLUMNS, which would then be in `first` but not in emit_cols and
    # could only enter `row_dict` via an unrelated future code change).
    fetch_template = config.CITATION_TEMPLATES.get(
        (database, table), config.DEFAULT_CITATION_TEMPLATE
    )
    fetch_added_cols = placeholder_columns(fetch_template) - set(emit_cols)
    for _c in fetch_added_cols:
        row_dict.pop(_c, None)

    # Step 8: single-row envelope. No pagination — fetch never paginates.
    return Envelope.for_rows(database=database, table=table, rows=[row_dict])
