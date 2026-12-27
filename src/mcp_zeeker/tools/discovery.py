"""
Discovery tool handlers — list_databases (registered), list_tables, describe_table.

D-01: Per-domain grouping. list_databases was registered in Phase 1;
list_tables and describe_table are registered in Phase 2 (this plan).

DISC-05 / D2-14 / D2-15: Both hidden and nonexistent tables are rejected by the
SAME code path (_resolve_table → _visible_tables → raise_unknown_table). This
guarantees that callers cannot distinguish a hidden table from a nonexistent one.
NEVER add a separate HIDDEN_TABLES check before calling _resolve_table — that
would create a detectable side-channel (Pitfall 1).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from time import perf_counter
from typing import Annotated

import structlog
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field, WrapValidator

from mcp_zeeker import config
from mcp_zeeker.core import directory
from mcp_zeeker.core.catalog import Operation
from mcp_zeeker.core.config_lookup import PublicTable, public_surface, public_table
from mcp_zeeker.core.datasette_client import (
    DatabaseSummary,
    DatasetteClient,
    QueryTimeoutError,
    UpstreamCallFailed,
)
from mcp_zeeker.core.envelope import Envelope, Pagination
from mcp_zeeker.core.errors import raise_upstream_unavailable
from mcp_zeeker.core.metadata_cache import MetadataCache
from mcp_zeeker.core.middleware.retrieved_at import get_tool_started_at
from mcp_zeeker.core.visibility import (
    _get_column_types,
    _get_database_summary,
    _resolve_table,
    _visible_tables,
    raise_unknown_database,
    raise_unknown_table,
)
from mcp_zeeker.server import mcp
from mcp_zeeker.tools.discovery_models import ColumnInfo, TableSchema

# Re-exports above keep `from mcp_zeeker.tools.discovery import raise_unknown_table`
# resolvable for Phase 2 tests (D3-06 — helpers moved to core/visibility.py in
# Phase 3 to avoid cross-`tools/` imports between discovery.py and retrieval.py).
__all__ = [
    "_resolve_table",
    "_visible_tables",
    "describe_table",
    "list_databases",
    "list_tables",
    "raise_unknown_database",
    "raise_unknown_table",
]

log = structlog.get_logger()

# Wall-clock ceiling for each full metadata probe (including any HTTP retry).
_DATABASE_DISCOVERY_TIMEOUT_S = 12.0

_DESCRIPTION = (
    "List Singapore legal databases on data.zeeker.sg, "
    "with one-line descriptions and visible table counts. "
    "If the complete catalog is unavailable, names the failed databases. "
    'Set view="collections" for the reviewed collection directory instead: one row per '
    "collection with purpose, tables, supported operations, search channels, limitations, "
    "license and attribution. It is read from local declarations (declared, availability "
    "unchecked; no promise of real-time availability or freshness) and needs no upstream "
    "call, so use it to choose a source before searching. Optional q matches collection "
    "id, label and alias text literally (1-100 characters); limit 1-20 (default 10); pass "
    "pagination.next_cursor as cursor. q, limit and cursor are rejected with the default "
    'view ("databases", the live inventory). '
    "Rate limits: 20/burst, 60/minute, 5000/day per IP. " + config.TOOL_TRAILER
)

_LIST_TABLES_DESCRIPTION = (
    "List visible tables in a Singapore legal database on data.zeeker.sg. "
    "Returns table names, row counts, and one-line descriptions. "
    "Hidden platform tables are excluded. "
    "Rate limits: 20/burst, 60/minute, 5000/day per IP. " + config.TOOL_TRAILER
)

_DESCRIBE_TABLE_DESCRIPTION = (
    "Describe the schema of a visible table on data.zeeker.sg, returning column names, "
    "types, light vs available column sets, URL-keyed support, and fragment support. "
    "Rate limits: 20/burst, 60/minute, 5000/day per IP. " + config.TOOL_TRAILER
)


# ---------------------------------------------------------------------------
# Shared helpers (DISC-05 / D2-14 / D2-15)
#
# raise_unknown_database, raise_unknown_table, _visible_tables, _resolve_table
# live in mcp_zeeker.core.visibility (Phase 3 / D3-06 move). They are re-exported
# at the top of this module for backward compatibility — Phase 2 tests still
# import them from `mcp_zeeker.tools.discovery`. The counter-patch identity
# `from mcp_zeeker.tools.discovery import raise_unknown_table` IS the same
# function object as `from mcp_zeeker.core.visibility import raise_unknown_table`
# (re-export is a name binding, not a wrapping shim).
# ---------------------------------------------------------------------------


def _supports_fragments(surface: dict[str, PublicTable], table: str) -> bool:
    """Return True if the table participates in an OPEN fragment relationship.

    Dual-direction semantic (Open Q1 resolution): True for BOTH parent tables AND
    fragment tables. This lets describe_table convey to clients that a table has a
    corresponding fragment companion regardless of which direction they query.
    PUB-1: only a parent join the resolver currently permits counts.
    """
    pt = surface.get(table)
    if pt is not None and pt.permits(Operation.PARENT_JOIN):
        return True  # table IS a fragment table (has a parent)
    # table IS a parent — check if any open fragment route references it
    return any(
        f.permits(Operation.PARENT_JOIN) and f.decl.fragment_of.parent_table == table
        for f in surface.values()
    )


def _structured_tables(surface: dict[str, PublicTable]) -> set[str]:
    """PUB-1: the public tables open to structured query (describe_table /
    query_table). `list_tables` and `list_databases.table_count` list and
    count only these, so a table public through another operation alone
    (e.g. search-only) is never offered for a call that would fail."""
    return {name for name, pt in surface.items() if pt.permits(Operation.STRUCTURED_QUERY)}


async def _permits_structured_query(database: str, table: str) -> bool:
    """Read from the same cached summary `_resolve_table` just read (no
    extra upstream request)."""
    summary = await _get_database_summary(database)
    pt = public_table(database, table, summary)
    return pt is not None and pt.permits(Operation.STRUCTURED_QUERY)


@dataclass(frozen=True)
class _DatabaseProbe:
    summary: DatabaseSummary | None
    elapsed_ms: float
    reason: str | None = None
    failure_type: str | None = None
    cause_type: str | None = None
    upstream_status: int | None = None


async def _database_probe(client: DatasetteClient, name: str) -> _DatabaseProbe:
    """Observe metadata or a fixed failure label without retaining exception text."""
    started = perf_counter()
    try:
        async with asyncio.timeout(_DATABASE_DISCOVERY_TIMEOUT_S):
            summary = await client.get_database(name)
    except Exception as exc:
        # CancelledError is a BaseException: caller cancellation still propagates.
        if isinstance(exc, (TimeoutError, QueryTimeoutError)):
            reason = "timed out"
        elif isinstance(exc, UpstreamCallFailed):
            reason = "upstream unavailable"
        elif isinstance(exc, ValueError):
            reason = "invalid upstream response"
        else:
            reason = "probe failed"
        return _DatabaseProbe(
            summary=None,
            elapsed_ms=round((perf_counter() - started) * 1000, 2),
            reason=reason,
            failure_type=type(exc).__name__,
            cause_type=type(exc.__cause__).__name__ if exc.__cause__ is not None else None,
            upstream_status=exc.status if isinstance(exc, UpstreamCallFailed) else None,
        )
    return _DatabaseProbe(summary, round((perf_counter() - started) * 1000, 2))


async def _database_summaries(client: DatasetteClient) -> list[DatabaseSummary]:
    """Probe concurrently, then keep the legacy complete-or-error contract."""
    # The allowlist bounds fan-out and starts with Judgements. TaskGroup drains
    # children on caller cancellation; reports stay in the allowlist order.
    databases = config.ALLOWED_DATABASES
    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(_database_probe(client, name)) for name in databases]
    probes = [task.result() for task in tasks]
    request_id = structlog.contextvars.get_contextvars().get("request_id")
    # On incomplete calls, successful sibling timings are part of the failure
    # receipt and must survive deployments with INFO logging filtered out.
    write_probe = log.warning if any(probe.reason is not None for probe in probes) else log.info
    summaries = []
    failed = []
    responded = []
    for name, probe in zip(databases, probes, strict=True):
        write_probe(
            "discovery_database_probe",
            tool="list_databases",
            database=name,
            elapsed_ms=probe.elapsed_ms,
            request_id=request_id,
            outcome="failed" if probe.reason is not None else "ok",
            failure_type=probe.failure_type,
            cause_type=probe.cause_type,
            upstream_status=probe.upstream_status,
        )
        if probe.summary is None:
            failed.append(f"{name} ({probe.reason})")
        else:
            summaries.append(probe.summary)
            responded.append(name)
    if failed:
        raise ToolError(
            "upstream_unavailable: Database catalog not returned. "
            f"Failed: {', '.join(failed)}. Responded: {', '.join(responded) or 'none'}."
        )
    return summaries


# ---------------------------------------------------------------------------
# Registered tool handlers
# ---------------------------------------------------------------------------


@mcp.tool(
    name="list_databases",
    description=_DESCRIPTION,
    annotations=ToolAnnotations(
        read_only_hint=True,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def list_databases(
    view: Annotated[
        str,
        WrapValidator(directory.tolerant),
        Field(
            description=(
                "'databases' (default): live inventory, one row per database. "
                "'collections': reviewed collection directory read from local "
                "declarations (no upstream request; availability unchecked)."
            )
        ),
    ] = directory.VIEW_DATABASES,
    q: Annotated[
        str | None,
        WrapValidator(directory.tolerant),
        Field(
            default=None,
            description=(
                "collections view only. Case-insensitive literal text matched against "
                "collection id, label and aliases; 1-100 characters after trimming."
            ),
        ),
    ] = None,
    limit: Annotated[
        int | None,
        WrapValidator(directory.tolerant_int),
        Field(
            default=None,
            json_schema_extra={"minimum": 1, "maximum": 20},
            description="collections view only. Max collections to return, 1-20; default 10.",
        ),
    ] = None,
    cursor: Annotated[
        str | None,
        WrapValidator(directory.tolerant),
        Field(
            default=None,
            description=(
                "collections view only. Opaque cursor from the previous response's "
                "pagination.next_cursor; valid only with the same q and limit and "
                "the same catalog revision, else invalid_cursor."
            ),
        ),
    ] = None,
) -> Envelope:
    """List databases (live) or the reviewed collection directory (CAT-2).

    `view="collections"` is catalog-only: no DatasetteClient, summary cache or
    metadata cache is touched, so it works with the upstream blocked. Everything
    below the early return is the unchanged Phase 1 / 6 live inventory.

    Phase 1 first tool — proves the end-to-end transport + envelope path.

    Phase 6 D6-03: each row carries per-row `license` + `license_url` sourced
    from `MetadataCache.current().license_for_sync(name)` (upstream
    `/-/metadata.json` non-empty wins, otherwise `config.LICENSES`). The
    envelope-level provenance still carries `LICENSE_MIXED` + `license_url=None`
    because the response spans all four DBs — the LLM reads the per-row
    attribution for the actual posture.
    """
    request = directory.check_options(view, q, limit, cursor)
    if request is not None:
        page = directory.build_page(
            config.CATALOG,
            request,
            evidence_date=config.CATALOG_EVIDENCE_DATE,
            retrieved_at=get_tool_started_at(),
        )
        return Envelope.for_collection_directory(
            rows=page.rows,
            pagination=Pagination(total=page.total, next_cursor=page.next_cursor),
        )
    client = DatasetteClient.current()
    summaries = await _database_summaries(client)
    rows = []
    # MetadataCache binding is guaranteed in production by app.py lifespan; in
    # direct-handler-call unit tests (tests/tools/test_discovery.py) the cache
    # may be unbound — fall back to config.LICENSES so the row-shape contract
    # holds without forcing every direct-call test to bind the cache. Mirrors
    # the `_license_pair` helper in core/envelope.py (Plan 06-02 Task 1).
    try:
        cache = MetadataCache.current()
        _cache_available = True
    except RuntimeError:
        cache = None
        _cache_available = False
    for name, summary in zip(config.ALLOWED_DATABASES, summaries, strict=True):
        # PUB-1: count only public tables (declared ∩ upstream-visible).
        # PUB-1: count exactly what list_tables lists (structured-query tables).
        visible_count = len(_structured_tables(public_surface(name, summary)))
        # D6-03: per-row license + license_url. license_url empty-string
        # collapses to None for clean JSON wire payload (mirrors envelope
        # factories — see core/envelope.py).
        if _cache_available:
            license_text, license_url = cache.license_for_sync(name)
        else:
            license_text, license_url = config.LICENSES.get(name, ("", ""))
        rows.append(
            {
                "name": name,
                "description": config.DATABASE_DESCRIPTIONS.get(name, ""),
                "table_count": visible_count,
                "license": license_text,
                "license_url": license_url or None,
            }
        )
    return Envelope.for_database_list(rows=rows)


@mcp.tool(
    name="list_tables",
    description=_LIST_TABLES_DESCRIPTION,
    annotations=ToolAnnotations(
        read_only_hint=True,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def list_tables(
    database: Annotated[str, Field(description="Database name (e.g. 'zeeker-judgements')")],
) -> Envelope:
    """List visible tables for a database (DISC-02).

    Filters out upstream-hidden tables and config.HIDDEN_TABLES entries.
    Merges upstream metadata descriptions with config.TABLE_DESCRIPTIONS fallback (D2-01).
    row_count passes through honestly as None when upstream reports null (D2-13).
    """
    if database not in config.ALLOWED_DATABASES:
        raise_unknown_database(database)

    try:
        summary = await DatasetteClient.current().get_database(database)
    except UpstreamCallFailed:
        # SAFE-1: never let the upstream exception text (it carries the URL)
        # reach the client. Same fixed literal as query_table's upstream path;
        # timeout-specific mapping is owned by the request-deadline work.
        raise_upstream_unavailable()
    surface = _structured_tables(public_surface(database, summary))

    rows = []
    for t in summary.tables:
        if t.name not in surface:
            continue
        meta = await MetadataCache.current().get_table_metadata(database, t.name)
        description = (meta or {}).get("description") or config.TABLE_DESCRIPTIONS.get(
            database, {}
        ).get(t.name, "")
        rows.append({"name": t.name, "row_count": t.count, "description": description})

    return Envelope.for_table_list(database=database, rows=rows)


@mcp.tool(
    name="describe_table",
    description=_DESCRIBE_TABLE_DESCRIPTION,
    annotations=ToolAnnotations(
        read_only_hint=True,
        idempotent_hint=True,
        open_world_hint=True,
    ),
)
async def describe_table(
    database: Annotated[str, Field(description="Database name (e.g. 'zeeker-judgements')")],
    table: Annotated[str, Field(description="Table name (e.g. 'judgments')")],
) -> Envelope:
    """Describe a visible table's schema (DISC-03, DISC-04, DISC-05).

    Returns exactly 8 fields per D2-12 locked shape. Hidden columns are stripped
    before building available_columns (D2-11). light_columns are intersected with
    available_columns to prevent config drift from leaking hidden columns (D2-11).

    Security: _resolve_table is the FIRST call — it is the ONLY gate for hidden
    and nonexistent tables (D2-15, Pitfall 1). Do NOT add a pre-check.
    """
    await _resolve_table(database, table)
    # PUB-1: schema is a structured-query surface. A table public only through
    # another operation (e.g. search-only) fails here — from the same cached
    # summary the gate read, before any further upstream request — exactly
    # like a nonexistent table.
    if not await _permits_structured_query(database, table):
        raise_unknown_table(database, table)

    # PERF-1: the same cached summary `_resolve_table` just read (no second fetch).
    summary = await _get_database_summary(database)
    surface = public_surface(database, summary)
    pt = surface.get(table)
    if pt is None or not pt.permits(Operation.STRUCTURED_QUERY):
        # The summary changed between the gate and this read: same error a
        # nonexistent table gets.
        raise_unknown_table(database, table)
    t = pt.upstream

    # PUB-1: declared fields ∩ upstream columns, in upstream order.
    available_columns = list(pt.columns)
    light_columns = [c for c in pt.decl.light if c in available_columns]

    column_types_map = await _get_column_types(database)
    # upstream wins: start from config fallback then overlay upstream
    types_for_table = {
        **config.COLUMN_TYPES.get(f"{database}.{table}", {}),
        **column_types_map.get(table, {}),
    }

    columns = []
    for c in available_columns:
        col_desc = await MetadataCache.current().get_column_description(database, table, c)
        if not col_desc:
            col_desc = config.COLUMN_DESCRIPTIONS.get(database, {}).get(table, {}).get(c, "")
        columns.append(
            ColumnInfo(
                name=c,
                type=types_for_table.get(c, "TEXT"),
                description=col_desc,
            )
        )

    # PUB-1: fetch is open only while the declared URL column is public —
    # the same resolver decision the fetch handler applies.
    url_keyed = pt.permits(Operation.URL_FETCH)

    supports_frags = _supports_fragments(surface, table)

    meta = await MetadataCache.current().get_table_metadata(database, table)
    description = (meta or {}).get("description") or config.TABLE_DESCRIPTIONS.get(
        database, {}
    ).get(table, "")

    schema = TableSchema(
        name=table,
        columns=columns,
        light_columns=light_columns,
        available_columns=available_columns,
        url_keyed=url_keyed,
        supports_fragments=supports_frags,
        row_count=t.count,
        description=description,
    )
    return Envelope.for_rows(database=database, table=table, rows=[schema.model_dump()])
