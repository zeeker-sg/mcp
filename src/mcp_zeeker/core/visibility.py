"""
Shared visibility helpers — table-level and column-level gates (D3-06, D3-07).

This module hosts the SINGLE-CALL-SITE gates that ensure:
- Hidden and nonexistent databases / tables / columns route through ONE helper
  each (raise_unknown_database, raise_unknown_table, raise_unknown_column),
  with no presence side-channel (Pitfall 1).
- Both Phase 2's discovery tools and Phase 3's retrieval tools consume the same
  helpers — cross-`tools/` imports were a smell, so the helpers now live in
  `core/` and `tools/discovery.py` re-exports them for backward compat.

CRITICAL (Pitfall 1): NEVER add a separate `if column in HIDDEN_COLUMNS:`
pre-check before `_visible_columns`. The counter-patch test in
`tests/tools/test_retrieval_side_channel.py` (Plan 03-02) asserts code-path
identity by patching `raise_unknown_column` and counting invocations. A
short-circuiting pre-check would break that assertion and leak presence info.
"""

from __future__ import annotations

from typing import NoReturn

from fastmcp.exceptions import ToolError

from mcp_zeeker import config
from mcp_zeeker.core.config_lookup import PublicTable, public_surface, public_table
from mcp_zeeker.core.datasette_client import DatabaseSummary, DatasetteClient
from mcp_zeeker.core.search_plan import ScopeProblem

# ---------------------------------------------------------------------------
# Sole-emission `raise_unknown_*` helpers (D2-14, D2-17, D3-07, D3-14)
# ---------------------------------------------------------------------------


def raise_unknown_database(database: str) -> NoReturn:
    """Single emission point for unknown_database errors (ERR-02, D2-17).

    Raises ToolError with a stable message prefix so callers can match on it.
    Called ONLY when database is not in config.ALLOWED_DATABASES.

    SAFE-1 (PR 12): the message is a FIXED literal. The rejected name is
    caller input and is never echoed (`database` is kept in the signature for
    call-site compatibility only).
    """
    del database
    raise ToolError("unknown_database: Database not found")


def raise_unknown_table(database: str, table: str) -> NoReturn:
    """Single emission point for unknown_table errors (D2-14, DISC-05).

    Used for BOTH hidden tables AND genuinely nonexistent tables — same function,
    same message text, no side-channel (D2-15).

    SAFE-1 (PR 12): the message is a FIXED literal. The rejected table name is
    caller input and is never echoed; a fixed literal also makes a hidden and a
    nonexistent table byte-identical, not merely same-shaped.
    """
    del database, table
    raise ToolError("unknown_table: Table not found")


def raise_unknown_column(database: str, table: str, column: str) -> NoReturn:
    """Single emission point for unknown_column errors (D3-07).

    Used for BOTH hidden columns AND genuinely nonexistent columns — same function,
    no side-channel. The counter-patch test in test_retrieval_side_channel.py
    proves code-path identity (Plan 03-02).

    SAFE-1 (PR 12): the message is a FIXED literal. The rejected column name
    (from filters / sort / columns) is caller input and is never echoed.
    """
    del database, table, column
    raise ToolError("unknown_column: Column not found")


def raise_unsupported_table_for_fetch(database: str, table: str) -> NoReturn:
    """Single emission point for fetch on a non-URL-keyed table (D3-14, FETCH-04).

    Raised when the caller asks fetch() for a table absent from config.URL_COLUMNS.
    """
    raise ToolError(f"unsupported_table_for_fetch: Table {database}.{table} has no URL column")


def raise_not_found(database: str, table: str) -> NoReturn:
    """Single emission point for fetch zero-row responses (D3-14 step 4, FETCH-05).

    URL is NEVER echoed (INJ-05). The {database}.{table} identifiers are safe
    (request identifiers, not user content).
    """
    raise ToolError(f"not_found: No row found in {database}.{table} for the given URL")


def raise_invalid_query() -> NoReturn:
    """Single emission point for invalid_query errors (D4-09, SEARCH-06, INJ-05).

    Triggered by THREE handler paths in Phase 4 search:
      (a) Empty or whitespace-only query (D4-19 step 1 — gate fires BEFORE
          escape_fts5; empty string would otherwise produce an FTS5 syntax
          error upstream).
      (b) Limit out-of-range from a direct caller bypassing the Pydantic
          Field(ge=1, le=100) clamp (D4-11 belt-and-suspenders).
      (c) All per-table fan-out tasks failed with upstream HTTP 400 — every
          target table returned an FTS5 syntax error (defensive, 04-RESEARCH
          §3.7). The orchestrator uses UpstreamCallFailed.status to detect this
          case and the handler maps it through this helper.

    INJ-05 / D3-09 / D4-07 / 04-RESEARCH §3.3 (Pitfall 5): the message is a
    FIXED literal. The user query string is NEVER interpolated, f-string'd,
    or otherwise echoed. Locked-catalog discipline mirrors filter_compiler's
    `invalid_filter_op:` fixed-literal pattern (T-03-01 / WR-02). The locked
    Phase 4 search-error catalog has exactly one search code (`invalid_query`)
    alongside the 6 retrieval codes — see PRD §12 / D3-12 / WR-02.
    """
    raise ToolError("invalid_query: query syntax not supported")


# SRCH-1: one FIXED literal per scope problem. Nothing the caller sent (a
# collection ID, a database, the query) is ever interpolated: each message
# names only what to do instead. `citing-cases` below is the catalog's
# structured-query-only collection, not an echo of the request (a test checks
# the literal names every such collection).
_INVALID_SCOPE_MESSAGES: dict[ScopeProblem, str] = {
    ScopeProblem.COLLECTION_COUNT: (
        "invalid_query: collections must list 1 to 9 collection IDs; omit it to search by database"
    ),
    ScopeProblem.BOTH_SELECTORS: ("invalid_query: pass either databases or collections, not both"),
    ScopeProblem.UNKNOWN_COLLECTION: (
        "invalid_query: unknown collection ID; "
        'list valid IDs with list_databases(view="collections")'
    ),
    ScopeProblem.QUERY_ONLY_COLLECTION: (
        "invalid_query: a selected collection cannot be searched; "
        "citing-cases is structured-query only, use query_table"
    ),
    ScopeProblem.TOO_BROAD: (
        "invalid_query: search scope too broad; select fewer collections or databases"
    ),
}


def raise_invalid_search_scope(problem: ScopeProblem) -> NoReturn:
    """Single emission point for a rejected search scope (SRCH-1).

    Raised before any upstream call. The code is `invalid_query`; the text is
    one of the fixed literals above, chosen by the closed `ScopeProblem` enum
    only. INJ-05: no argument of this function is caller-supplied text.
    """
    raise ToolError(_INVALID_SCOPE_MESSAGES[problem])


# EVID-1: a fragment (passage) row is cited through its parent's source
# locator, which only the parent-URL join supplies (fragments carry no URL and
# the parent key is withheld). Fixed literal: nothing the caller sent.
UNCITABLE_FRAGMENT_QUERY_MESSAGE = (
    "invalid_query: fragment rows can only be cited through their parent; "
    "add an exact filter on the parent's URL column"
)


def raise_uncitable_fragment_query() -> NoReturn:
    """Single emission point for a fragment-table `query_table` call that
    could only return uncitable rows (no exact parent-URL filter). Raised
    before the table-rows request. INJ-05: fixed literal, no arguments."""
    raise ToolError(UNCITABLE_FRAGMENT_QUERY_MESSAGE)


# ---------------------------------------------------------------------------
# Table-level visibility (Phase 2 extract from tools/discovery.py)
# ---------------------------------------------------------------------------


async def _get_database_summary(database: str) -> DatabaseSummary:
    """Fetch a DatabaseSummary for `database`, using the DatabaseSummaryCache
    when available (#6c / #10), falling back to direct DatasetteClient call
    when the cache is not bound (test compat).

    This is the single shared entry point for /{db}.json fetches — both
    _visible_tables and _visible_columns route through it, so the cache
    eliminates redundant upstream calls across both paths."""
    try:
        from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache

        return await DatabaseSummaryCache.current().get_database(database)
    except RuntimeError:
        # Cache not bound — fall back to direct client call (test paths).
        return await DatasetteClient.current().get_database(database)


async def _get_column_types(database: str) -> dict[str, dict[str, str]]:
    """{table: {column: sql_type}} for `database`: cached for one TTL by the
    DatabaseSummaryCache when bound (PERF-1), else a direct fail-soft read
    (test compat). Fail-soft: {} on any failure; callers merge config types."""
    try:
        from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache

        cache = DatabaseSummaryCache.current()
    except RuntimeError:
        return await DatasetteClient.current().get_table_column_types(database)
    return await cache.get_column_types(database)


async def _visible_tables(database: str) -> set[str]:
    """Return the set of PUBLIC table names for a database (PUB-1).

    Public = declared in config.CATALOG ∩ present and visible upstream ∩ not
    config-hidden — computed by the single resolver
    `core.config_lookup.public_surface`. An undeclared upstream table is
    absent here exactly like a nonexistent one (DISC-05: both fail
    `name not in visible`).

    CRITICAL (Pitfall 1): NEVER add a separate HIDDEN_TABLES pre-check before
    calling this function. The DISC-05 side-channel test detects separate code
    paths by patching raise_unknown_table and counting calls. A pre-check would
    short-circuit some paths and break the counter assertion.
    """
    summary = await _get_database_summary(database)
    return set(public_surface(database, summary))


async def _public_table(database: str, table: str) -> PublicTable:
    """Resolve database.table to its public view, or raise the same
    unknown_database / unknown_table error a nonexistent name gets."""
    if database not in config.ALLOWED_DATABASES:
        raise_unknown_database(database)
    summary = await _get_database_summary(database)
    pt = public_table(database, table, summary)
    if pt is None:
        raise_unknown_table(database, table)
    return pt


async def _resolve_table(database: str, table: str) -> None:
    """Validate database exists and table is visible.

    Raises raise_unknown_database if database not in ALLOWED_DATABASES.
    Raises raise_unknown_table if table is hidden OR nonexistent.

    D2-15: same code path for hidden and nonexistent — no side-channel.
    Both hidden and nonexistent tables fail the `table not in visible` dict
    check; raise_unknown_table is the single emission point for both cases.
    """
    if database not in config.ALLOWED_DATABASES:
        raise_unknown_database(database)
    visible = await _visible_tables(database)
    if table not in visible:
        raise_unknown_table(database, table)


# ---------------------------------------------------------------------------
# Column-level visibility (Phase 3, D3-06 — mirrors _visible_tables shape)
# ---------------------------------------------------------------------------


async def _visible_columns(database: str, table: str) -> set[str]:
    """Return the set of PUBLIC column names for database.table (PUB-1).

    Declared fields ∩ upstream columns − withheld identifiers, from the single
    resolver. An undeclared upstream column is absent exactly like a
    nonexistent one. Reads via `_get_database_summary(database)` — the same
    upstream call used by `_visible_tables` (D3-06 / Pitfall 5).

    CRITICAL (Pitfall 1): NEVER add a separate HIDDEN_COLUMNS pre-check before
    this function — the counter-patch test in test_retrieval_side_channel.py
    detects separate code paths via raise_unknown_column invocation counts.
    """
    summary = await _get_database_summary(database)
    pt = public_table(database, table, summary)
    return set(pt.columns) if pt is not None else set()
