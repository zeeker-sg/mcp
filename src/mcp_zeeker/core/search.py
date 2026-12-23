"""
Search orchestration — auto-discovery + per-table fan-out + merge
(round-robin per D4-05, or Reciprocal Rank Fusion per issue #12 Phase 2)
(D4-02 / D4-05 / D4-12 / D4-18).

This module is the SOLE search orchestrator. The handler in `tools/search.py`
delegates discovery (`searchable_tables_for`, `resolve_preview_columns`) and
the concurrent fan-out (`fan_out_search`) here; no inline per-table dispatch.

Public surface:
- `resolve_preview_columns(db, table, available)` — pure helper, D4-12 (Plan
  04-01).
- `searchable_tables_for(db)` — FOUR-gate filter (fts_table-not-null / visible
  / not-denylist-suffix / preview-columns-resolvable), D4-02 (Plan 04-02).
- `fan_out_search(escaped_query, target_tables, per_table_limit)` —
  `anyio.create_task_group` + `move_on_after(config.SEARCH_FAN_OUT_TIMEOUT_S)`
  per D4-06; `zip_longest`
  round-robin merge per D4-05 ("legacy" / "bm25" modes) or `_rrf_merge`
  ("bm25_rrf" — issue #12 Phase 2); returns 4-tuple including per-failure
  status codes for D4-09 case (c) detection (Plan 04-02).

Security properties (auditable by inspection):
- All HTTP IO routes through `DatasetteClient.current().get_table_rows(...)`
  (D-13 / D-14 / D-16 — retry-once-with-jitter inherited unchanged).
- `fts_table is not None` is the LOAD-BEARING discovery gate (04-RESEARCH §3.2
  / Pitfall 3): Datasette silently ignores `_search=` on non-FTS tables and
  would otherwise surface rowid-ordered rows as fake "search results."
  pdpc.enforcement_decisions is the canonical case (no FTS index upstream).
- NO user-supplied query text in any ToolError message or log line (INJ-05 /
  D3-09 / D4-07). Per-table failure log bindings expose `database`, `table`,
  and `error_class` only — NEVER the query string.
- Heavy columns (config.HEAVY_COLUMNS) can NEVER be selected as preview
  fields — `resolve_preview_columns` filters at resolution time so an
  override entry naming a heavy column cannot smuggle it into the preview
  shape (D3-04 defense-in-depth / D4-12).
- `fan_out_search` NEVER raises: per-table failures are captured in
  `failure_statuses` and the handler decides error mapping (D4-09).

Phase 6 / Plan 06-02 extends per-row shape from 6 keys to 9 keys: each
normalized search row now also carries `license`, `license_url`, and
`citation` per D6-03 (per-row license/license_url on multi-DB envelopes) and
D6-05 (per-row citation via `synthesize_citation`). The envelope-level
provenance still carries `LICENSE_MIXED` + `license_url=None` because the
response spans multiple DBs.

Issue #12 Phase 1 extends the shape to 10 keys with `_score` — the raw
negative bm25() relevance score on the SQL-ranked path
(`config.SEARCH_RANKING != "legacy"`, requires the owner UPSTREAM_TOKEN),
None on the legacy path. `build_bm25_sql` is the pure SQL builder; the user
query reaches SQL ONLY as the bound `:search_query` named parameter, and the
only interpolated identifiers are table/fts names from upstream discovery
metadata plus validated numeric bm25 weights from config.SEARCH_BM25_WEIGHTS.

Issue #12 Phase 2 replaces the round-robin merge with Reciprocal Rank Fusion
(`_rrf_merge`) when `config.SEARCH_RANKING == "bm25_rrf"`: per-table lists
are already relevance-ordered (BM25 ascending), fused score(doc) =
Σ 1/(k + rank_in_list) across every list the doc appears in, dedup ACROSS
lists by the row's non-null `url` (null-url rows never merge). On this merge
path each output row carries an ELEVENTH key, `_fused_score` (float, higher =
better) — rows merged by `_round_robin_merge` ("legacy" and "bm25" modes)
keep the 10-key shape. Round-robin therefore stays available behind the flag.

Issue #12 Phase 3 adds fragment passage search (MaxP feeding RRF): body text
(e.g. full judgment paragraphs) is only FTS-indexed in `*_fragments_fts`
tables, which discovery denylists. `fragment_sources_for` discovers
config.SEARCH_FRAGMENT_SOURCES entries whose fragment fts exists upstream AND
whose PARENT table passes the existing gates (visible + preview-resolvable);
`build_maxp_sql` rolls fragment matches up to the parent document
(`MIN(bm25(<frag_fts>, ...))` per parent — bm25 is negative, so MIN = the
best passage = MaxP). The resulting rows ARE parent rows (`database=<db>`,
`table=<parent_table>`), so the D4-13 post-filter, citations, and the RRF
url-identity dedup all stay coherent — a judgment found via both its summary
and its body fuses upward. Fragment lists join the fan-out as additional
merge inputs keyed `(db, "<frag_table>→<parent_table>")`, and their
upstream totals use the distinct key `"<db>.<fragment_table>"` so
observability distinguishes passage hits. Legacy mode adds NO fragment
sources (denylist behavior unchanged — the SQL path needs the owner token).

References: D4-02 / D4-05 / D4-12 / D4-18, 04-RESEARCH.md §3.1 / §3.2 / §3.7 /
§3.8, 04-PATTERNS.md (search orchestrator templates).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from itertools import zip_longest

import anyio
import structlog

from mcp_zeeker import config
from mcp_zeeker.core import deadline
from mcp_zeeker.core.catalog import Operation
from mcp_zeeker.core.citation import (
    citation_input_columns,
    citation_locator_column,
    citation_locator_missing,
    synthesize_citation,
)
from mcp_zeeker.core.config_lookup import public_fields, public_surface
from mcp_zeeker.core.datasette_client import (
    DatabaseSummary,
    DatasetteClient,
    QueryTimeoutError,
    UpstreamCallFailed,
)
from mcp_zeeker.core.metadata_cache import MetadataCache
from mcp_zeeker.core.middleware.retrieved_at import get_tool_started_at
from mcp_zeeker.core.search_plan import Channel, PlanTarget, SearchPlan
from mcp_zeeker.core.upstream_limiter import SEARCH, upstream_work_class
from mcp_zeeker.core.visibility import _get_database_summary

log = structlog.get_logger()


class ResolvedPreview(dict):
    """A resolved preview mapping that remembers the PUBLIC columns it was
    resolved against (PUB-1).

    Behaves exactly like the `{"title", "date", "summary", "url"}` dict it
    always was. `public_columns` is the `available` set passed to
    `resolve_preview_columns` — the table's resolved public columns (declared
    ∩ exposed upstream ∩ not hidden). Everything that later names a column
    upstream for this target, or reads one back (`_approved_columns`), is
    confined to it, so the rule travels with the preview through every
    dispatch path — the search tool, the passage rollup and the index warmer
    — without a second lookup.
    """

    __slots__ = ("public_columns",)

    def __init__(self, fields: dict[str, str | None], public_columns: set[str]) -> None:
        super().__init__(fields)
        self.public_columns: frozenset[str] = frozenset(public_columns)


def _approved_columns(db: str, table: str, preview: dict[str, str | None]) -> frozenset[str]:
    """The columns of `db.table` search may name upstream and read back
    (PUB-1) — the ONE approval behind the table-API `_col` list, both SQL
    select lists and the citation.

    They are the resolved public columns carried by the preview
    (`ResolvedPreview`). A citation input outside them — hidden by
    configuration or absent upstream — is left out of the request, and the
    citation is rendered without it, exactly as when its value is blank. (A
    non-public MANDATORY locator never gets this far:
    `resolve_preview_columns` drops the table before dispatch.)

    A caller holding a plain mapping has no upstream resolution; it gets the
    configuration-level approval instead (declared fields minus hidden —
    `public_fields`, empty for an undeclared table), never the raw template.
    """
    approved = getattr(preview, "public_columns", None)
    return public_fields(db, table) if approved is None else approved


def resolve_preview_columns(
    db: str,
    table: str,
    available: set[str],
) -> dict[str, str | None] | None:
    """Resolve the 4 preview fields → upstream column name (or None) — D4-12.

    Pure function. SOLE call-site for `config.SEARCH_PREVIEW_DEFAULTS` and
    `config.SEARCH_PREVIEW_OVERRIDES`. Heavy columns (`config.HEAVY_COLUMNS`)
    are filtered at resolution time so a heavy column name appearing in
    `SEARCH_PREVIEW_OVERRIDES` cannot smuggle a heavy field into the preview
    shape (D3-04 defense-in-depth / D4-12).

    Resolution order per field:
      1. `SEARCH_PREVIEW_OVERRIDES["<db>.<table>"][<field>]` if present →
         the reviewed mapping for this field. `None` means "explicitly
         suppress this field — emit null in the preview row". A column name
         is used only if it is in `available` AND NOT in
         `config.HEAVY_COLUMNS` (PUB-1: an override follows the same field
         restrictions as any other read — a hidden or missing column is
         never selected). Otherwise the field is suppressed; it does NOT
         fall through to the default candidates.
      2. First column in `SEARCH_PREVIEW_DEFAULTS[<field>]` (ordered tuple)
         that is in `available` AND NOT in `config.HEAVY_COLUMNS` → use it.
      3. Otherwise → `None` (field will be null in the preview row).

    Returns `None` (drop signal) when `title` or `url` cannot be resolved —
    including when the override naming it is unavailable — or when the
    table's declared citation locator (config.CITATION_LOCATOR_COLUMNS) is
    not in `available`, so a table whose locator is not public is never
    dispatched: its rows could not be cited, and the locator is never named
    upstream.
    The caller (`searchable_tables_for`) drops the table from the fan-out
    with a structured `search_table_no_preview_columns` warning.

    Args:
        db: database name (used to construct the `<db>.<table>` override key).
        table: table name (used to construct the `<db>.<table>` override key).
        available: set of column names visible on this table.

    Returns:
        Dict with keys exactly `{"title", "date", "summary", "url"}` mapping
        to a column name (`str`) or `None` (field suppressed); OR `None` when
        title/url cannot be resolved (drop the table).
    """
    overrides = config.SEARCH_PREVIEW_OVERRIDES.get(f"{db}.{table}", {})
    out: dict[str, str | None] = {}
    for field, candidates in config.SEARCH_PREVIEW_DEFAULTS.items():
        if field in overrides:
            override = overrides[field]
            usable = override in available and override not in config.HEAVY_COLUMNS
            out[field] = override if usable else None
            continue
        chosen: str | None = None
        for cand in candidates:
            if cand in available and cand not in config.HEAVY_COLUMNS:
                chosen = cand
                break
        out[field] = chosen
    if out.get("title") is None or out.get("url") is None:
        return None
    # PUB-1 / EVID-1: the mandatory locator must itself be a public column —
    # also when the preview URL resolved from a different column.
    locator = citation_locator_column(db, table)
    if locator is not None and locator not in available:
        return None
    return ResolvedPreview(out, available)


def _fts_indexed_columns(summary: DatabaseSummary, fts_table: str) -> list[str]:
    """Derive the FTS5 indexed-column ORDER for `fts_table` from the summary.

    Issue #12 Phase 1: the fts virtual table appears in the same
    /{db}.json summary the discovery path already fetched (hidden=True
    upstream, but this lookup scans `summary.tables` directly — visibility
    gates apply to content tables, not the fts sidecar). Its indexed columns
    are its column list MINUS the two pseudo-columns sqlite-utils/Datasette
    surface: one named the same as the fts table itself, and `rank`.
    ORDER IS LOAD-BEARING: `bm25(<fts>, w1, w2, ...)` takes one weight per
    indexed column in FTS column order.

    Returns [] when the fts table is absent from the summary (defensive —
    the caller falls back to legacy dispatch for that table rather than
    building an unweightable SQL query). No extra upstream round-trip
    (#6b / #9 memoization pattern preserved).
    """
    for t in summary.tables:
        if t.name == fts_table:
            return [c for c in t.columns if c != fts_table and c != "rank"]
    return []


async def searchable_tables_for(
    db: str,
    *,
    summary: DatabaseSummary | None = None,
    visible: set[str] | None = None,
) -> list[tuple[str, dict[str, str | None], str, list[str]]]:
    """Discover FTS-indexed, visible, non-denied, preview-resolvable tables (D4-02).

    Applies the FOUR-gate filter per 04-RESEARCH §3.2 in order:

      1. `fts_table is not None` on TableSummary — FTS index exists upstream.
         This gate is LOAD-BEARING for safety (04-RESEARCH §3.2, Pitfall 3):
         Datasette silently ignores `_search=` on non-FTS tables and would
         otherwise return rowid-ordered rows as fake "search results."
      2. Table is in `_visible_tables(db)` — Phase 2 hidden-flag + HIDDEN_TABLES.
      3. Table name does NOT end with any pattern in
         `config.SEARCH_DENYLIST_PATTERNS` (initial value: `("_fragments",)` — D4-04).
      4. `resolve_preview_columns(db, table, available)` returns non-null
         title AND url — D4-12 drop signal; logs `search_table_no_preview_columns`.

    Reads from `DatasetteClient.current().get_database(db)` (or the provided
    `summary` for request-scoped memoization — #6b / #9). Does NOT consume
    `MetadataCache.get_table_metadata` because /-/metadata.json is sparse and
    lacks the `fts_table` field (04-RESEARCH §3.2 corrected planner input).

    #6b / #9: Returns `(table_name, preview, fts_table, fts_columns)` tuples
    so the handler no longer needs to re-fetch columns via
    `_visible_columns(db, table)` per table — the preview is resolved once
    here from `TableSummary.columns`, which is the same source
    `_visible_columns` would read. This eliminates the per-table
    `get_database` round-trip that dominated the old discovery cost.

    Issue #12 Phase 1 extends the tuple with `fts_table` (the FTS5 virtual
    table name — non-None by gate 1) and `fts_columns` (its indexed-column
    ORDER via `_fts_indexed_columns`, derived from the SAME summary — no
    extra round-trip). `fts_columns` may be [] when the fts sidecar is
    absent from the summary; the SQL dispatch path treats that as a
    fall-back-to-legacy signal for the table.

    The optional `summary` and `visible` parameters enable request-scoped
    memoization (#6b): when the handler pre-fetches `get_database(db)` once
    and computes `_visible_tables` from it, passing both in collapses
    `2 + N` `get_database` calls per DB to exactly 1 (#9).

    Returns a list in upstream metadata order — deterministic for tests.
    Iteration order matches `summary.tables` upstream order so the handler's
    alphabetical-DB sort plus this in-DB order gives a fully deterministic
    round-robin merge (D4-05 / 04-RESEARCH §3.9).

    INJ-05 / D4-07: the `search_table_no_preview_columns` log binding exposes
    `database` and `table` only — the query string is never bound here (this
    function does not receive the query at all; the contract isolates the
    discovery surface from query content).
    """
    if summary is None:
        # Through the shared summary cache (one upstream read per database
        # per TTL), like every other reader of `/{db}.json`.
        summary = await _get_database_summary(db)
    assert summary is not None  # for type checkers; always assigned above
    targets = declared_search_targets(db, summary)
    out = [
        (r.table, r.preview, r.fts_table, list(r.fts_columns))
        for r in targets.records
        if visible is None or r.table in visible
    ]
    for closed in targets.skipped:
        if closed.channel is Channel.RECORD and closed.cause is ChannelClosed.PREVIEW_UNRESOLVABLE:
            log.warning("search_table_no_preview_columns", database=db, table=closed.table)
    return out


@dataclass(frozen=True)
class RecordTarget:
    """One open record-search channel (PUB-1): a declared, public table whose
    live FTS index holds only declared search fields."""

    table: str
    preview: dict[str, str | None]
    fts_table: str
    fts_columns: tuple[str, ...]  # confined index columns, FTS order
    # SRCH-1: the declared parent-key column (`PassageSearch.key`), set only
    # where a record hit's key will actually be read (`_record_key_read`) on
    # a table that declares a passage route and has the column upstream.
    # Private: see `_with_parent_key`.
    parent_key: str | None = None


class ChannelClosed(StrEnum):
    """Why a DECLARED search channel cannot run right now. Internal causes:
    they are logged privately and mapped to a smaller public vocabulary before
    anything is served (an unconfined index is drift, reported privately)."""

    SOURCE_MISSING = "source_missing"  # declared table absent or hidden upstream
    INDEX_MISSING = "index_missing"  # no full-text index upstream for the channel
    INDEX_UNCONFINED = "index_unconfined"  # index holds a column outside the declared fields
    PREVIEW_UNRESOLVABLE = "preview_unresolvable"  # no title/url column to build a row from
    METADATA_UNAVAILABLE = "metadata_unavailable"  # the database summary could not be read


@dataclass(frozen=True)
class ClosedChannel:
    """A declared channel that is closed. `table` is always the PUBLIC table
    (the parent for a passage channel) — never a fragment or index name."""

    table: str
    channel: Channel
    cause: ChannelClosed


@dataclass(frozen=True)
class SearchTargets:
    """Declared search targets for one database ∩ one upstream summary.

    `records` / `passages` are the channels that may be dispatched (and
    warmed), in upstream table order; `skipped` lists every other DECLARED
    channel with the reason it is closed — including a declared table that is
    absent or hidden upstream. Citation inputs need no gate of their own:
    every citation placeholder is a declared field (config.CATALOG.problems()
    enforces it), so the citation can never select an undeclared column.
    Undeclared upstream tables never appear here at all — not even as skipped
    — so nothing about them can reach a response or a log line.
    """

    records: tuple[RecordTarget, ...]
    passages: tuple[FragmentSource, ...]
    skipped: tuple[ClosedChannel, ...]


def _record_key_read(passage_open: bool) -> bool:
    """Whether a record hit's parent key is read at all in this ranking mode
    — the record query names that one non-public column only then (PUB-1).

    - `bm25_rrf`: the key is the fusion identity, with the table's passage
      channel open or closed (two records of one list that share a URL),
      while SEARCH_RRF_SEPARATE_SOURCES is on. Off = the 3171d2f URL-only
      fusion, which never reads a key: the request is the base request.
    - plain `bm25`: the key is read by the passage fold only, so only while
      the table's passage channel is open.
    `legacy` never gets here with a passage route wanted.
    """
    if config.SEARCH_RANKING == "bm25_rrf":
        return config.SEARCH_RRF_SEPARATE_SOURCES
    return passage_open


def declared_search_targets(db: str, summary: DatabaseSummary) -> SearchTargets:
    """THE search seam (PUB-1): declared searchable ∩ upstream index.

    Pure — no I/O, no logging. A record channel is open when the resolver
    permits `search_record` (declared, public, index confined to declared
    fields), the preview resolves over PUBLIC columns, and every citation
    input is public. A passage channel additionally needs the parent's
    passage route open (`search_passage`). `resolve_plan` scopes this to one
    search plan.
    """
    surface = public_surface(db, summary)
    by_name = {t.name: t for t in summary.tables}
    passages_on = config.passage_search_enabled()
    records: list[RecordTarget] = []
    passages: list[FragmentSource] = []
    skipped: list[ClosedChannel] = []

    def wanted(decl) -> tuple[bool, bool]:
        # D4-04 denylist kept as defence in depth: a fragment table is never
        # a record target even if one were declared searchable by mistake.
        record = decl.record_search is not None and not any(
            decl.table.endswith(pat) for pat in config.SEARCH_DENYLIST_PATTERNS
        )
        return record, decl.passage_search is not None and passages_on

    for t in summary.tables:
        pt = surface.get(t.name)
        if pt is None:
            continue
        decl = pt.decl
        cols = set(pt.columns)
        wants_record, wants_passage = wanted(decl)
        if not (wants_record or wants_passage):
            continue
        preview = resolve_preview_columns(db, t.name, cols)
        if preview is None:
            if wants_record:
                skipped.append(
                    ClosedChannel(t.name, Channel.RECORD, ChannelClosed.PREVIEW_UNRESOLVABLE)
                )
            if wants_passage:
                skipped.append(
                    ClosedChannel(t.name, Channel.PASSAGE, ChannelClosed.PREVIEW_UNRESOLVABLE)
                )
            continue
        passage_open = (
            wants_passage
            and pt.permits(Operation.SEARCH_PASSAGE)
            and by_name.get(decl.passage_search.fragment_table) is not None
            and pt.passage_index is not None
        )
        if wants_record:
            if pt.permits(Operation.SEARCH_RECORD) and pt.record_index is not None:
                records.append(
                    RecordTarget(
                        t.name,
                        preview,
                        t.fts_table,
                        pt.record_index,
                        parent_key=(
                            decl.passage_search.key
                            if wants_passage
                            and decl.passage_search.key in t.columns
                            and _record_key_read(passage_open)
                            else None
                        ),
                    )
                )
            else:
                has_index = bool(t.fts_table) and t.fts_table != t.name
                cause = ChannelClosed.INDEX_UNCONFINED if has_index else ChannelClosed.INDEX_MISSING
                skipped.append(ClosedChannel(t.name, Channel.RECORD, cause))
        if wants_passage:
            ps = decl.passage_search
            frag = by_name.get(ps.fragment_table)
            if passage_open:
                passages.append(
                    FragmentSource(
                        fragment_table=ps.fragment_table,
                        fragment_fts=frag.fts_table,
                        fragment_fts_columns=list(pt.passage_index),
                        parent_table=t.name,
                        parent_link=ps.link,
                        parent_key=ps.key,
                        preview=preview,
                    )
                )
            else:
                has_index = (
                    frag is not None
                    and not frag.hidden
                    and bool(frag.fts_table)
                    and ps.link in frag.columns
                    and ps.key in t.columns
                )
                cause = ChannelClosed.INDEX_UNCONFINED if has_index else ChannelClosed.INDEX_MISSING
                skipped.append(ClosedChannel(t.name, Channel.PASSAGE, cause))
    # Declared search tables that are not public right now (absent or hidden
    # upstream, or config-hidden): an explicit gap, never a silent omission.
    for decl in config.CATALOG.tables_in(db):
        if not decl.operations or decl.table in surface:
            continue
        wants_record, wants_passage = wanted(decl)
        if wants_record:
            skipped.append(ClosedChannel(decl.table, Channel.RECORD, ChannelClosed.SOURCE_MISSING))
        if wants_passage:
            skipped.append(ClosedChannel(decl.table, Channel.PASSAGE, ChannelClosed.SOURCE_MISSING))
    return SearchTargets(tuple(records), tuple(passages), tuple(skipped))


@dataclass(frozen=True)
class ResolvedTarget:
    """One planned target ∩ live upstream metadata.

    Exactly one of `record` / `passage` / `closed` is set: an executable
    record dispatch, an executable passage dispatch, or the reason the
    channel cannot run.

    `queryable` says whether `query_table` can serve a citable row of the
    public table right now: structured query is open AND the table's declared
    citation locator is one of its public columns (it decides the `next`
    action offered for a gap — a read that cannot be cited is a dead end, so
    it is never recommended). `total_key` is the
    `upstream_total_hits` key of an executable target — always a publicly
    named table, or None when there is no public name to report under.
    """

    target: PlanTarget
    record: RecordTarget | None = None
    passage: FragmentSource | None = None
    closed: ChannelClosed | None = None
    queryable: bool = False
    total_key: str | None = None

    @property
    def executable(self) -> bool:
        return self.closed is None


def resolve_plan(
    plan: SearchPlan, summaries: Mapping[str, DatabaseSummary | None]
) -> tuple[ResolvedTarget, ...]:
    """Intersect a frozen plan with upstream metadata, target by target.

    Pure. Returns one ResolvedTarget per planned target, in plan order — the
    plan is never shortened here. Only tables the plan names are considered,
    so a table outside the selected scope can never be dispatched. A database
    whose summary is None (its metadata could not be read) closes every
    target in it with METADATA_UNAVAILABLE.
    """
    per_db: dict[str, SearchTargets] = {}
    surfaces: dict[str, dict] = {}
    for db in plan.databases:
        summary = summaries.get(db)
        if summary is not None:
            per_db[db] = declared_search_targets(db, summary)
            surfaces[db] = public_surface(db, summary)
    out: list[ResolvedTarget] = []
    for target in plan.targets:
        found = per_db.get(target.database)
        if found is None:
            out.append(ResolvedTarget(target, closed=ChannelClosed.METADATA_UNAVAILABLE))
            continue
        surface = surfaces[target.database]
        public = surface.get(target.table)
        # EVID-1: a row is cited through its declared locator. With that
        # column hidden or missing upstream (not a resolved public column)
        # `query_table` cannot return a citable row either. A table that
        # declares no locator has no such precondition.
        locator = citation_locator_column(target.database, target.table)
        queryable = (
            public is not None
            and public.permits(Operation.STRUCTURED_QUERY)
            and (locator is None or locator in public.column_set)
        )
        if target.channel is Channel.RECORD:
            record = next((r for r in found.records if r.table == target.table), None)
            if record is not None:
                out.append(
                    ResolvedTarget(target, record=record, queryable=queryable, total_key=target.key)
                )
                continue
        else:
            passage = next((p for p in found.passages if p.parent_table == target.table), None)
            if passage is not None:
                # Passage totals keep their legacy key, "<db>.<fragment table>",
                # only while that fragment table is itself a public table.
                key = (
                    f"{target.database}.{passage.fragment_table}"
                    if passage.fragment_table in surface
                    else None
                )
                out.append(
                    ResolvedTarget(target, passage=passage, queryable=queryable, total_key=key)
                )
                continue
        cause = next(
            (
                s.cause
                for s in found.skipped
                if s.table == target.table and s.channel is target.channel
            ),
            ChannelClosed.SOURCE_MISSING,
        )
        out.append(ResolvedTarget(target, closed=cause, queryable=queryable))
    assert len(out) == len(plan.targets)
    return tuple(out)


def log_closed_targets(resolved: Sequence[ResolvedTarget]) -> None:
    """Structured warning for a planned table with no usable preview columns.
    Identifiers only (database + public table) — this path never sees the
    query (INJ-05 / D4-07)."""
    for r in resolved:
        if r.closed is not ChannelClosed.PREVIEW_UNRESOLVABLE:
            continue
        event = (
            "search_table_no_preview_columns"
            if r.target.channel is Channel.RECORD
            else "search_fragment_parent_no_preview"
        )
        log.warning(event, database=r.target.database, table=r.target.table)


def dispatch_order(
    resolved: Sequence[ResolvedTarget], summaries: Mapping[str, DatabaseSummary | None]
) -> list[ResolvedTarget]:
    """Executable targets in the legacy dispatch order: every record target
    (databases alphabetically, tables in upstream metadata order), then every
    passage target in the same order. The merge depends on this order, so it
    is fixed here rather than taken from the plan."""
    position = {
        (db, t.name): i
        for db, summary in summaries.items()
        if summary is not None
        for i, t in enumerate(summary.tables)
    }

    def key(r: ResolvedTarget) -> tuple[int, str, int]:
        t = r.target
        return (
            0 if t.channel is Channel.RECORD else 1,
            t.database,
            position.get((t.database, t.table), len(position)),
        )

    return sorted((r for r in resolved if r.executable), key=key)


def _qi(name: str) -> str:
    """Defensive SQLite identifier quoting (shared by both SQL builders).

    Names come from upstream discovery metadata / config (trusted relative to
    user input) but are quoted defensively anyway — doubling any embedded `"`
    is the SQLite identifier-escape rule. User query text NEVER flows here
    (it travels only as the bound :search_query parameter — INJ-05 / D3-09).
    """
    return '"' + name.replace('"', '""') + '"'


def match_column_for(db: str, table: str) -> str | None:
    """The one index column a query on `db.table` is matched against, or None
    (match on the whole index). EVID-1: sole reader of
    config.SEARCH_MATCH_COLUMNS — a table whose record index also holds a
    withheld field is searched on its approved column only."""
    return config.SEARCH_MATCH_COLUMNS.get(f"{db}.{table}")


def _match_target(db: str, table: str, fts_quoted: str) -> str:
    """Left-hand side of `MATCH :search_query` for `db.table`'s record index.

    Normally the FTS table itself (match on every indexed column). With a
    declared match column it is `<fts>.<column>`: FTS5 then parses the bound
    query as a complete expression and intersects it with that one column, so
    no query syntax — a `summary:` prefix, a `-{title}` set, parentheses,
    quotes, NOT, NEAR — can reach another column (a nested column filter can
    only narrow). The query stays a bound parameter; nothing is spliced into
    it. Datasette's own `_search_<column>=` uses the same form.
    """
    column = match_column_for(db, table)
    return fts_quoted if column is None else f"{fts_quoted}.{_qi(column)}"


def _metadata_ranked(db: str, table: str) -> bool:
    """Whether `db.table`'s hits are ordered on approved metadata instead of
    bm25 (PUB-1 / EVID-1): sole reader of config.SEARCH_METADATA_RANKED_TABLES
    — the tables that declare withheld fields when the operator option
    SEARCH_WITHHELD_TABLE_ORDER is "date", none under the default "bm25"."""
    return f"{db}.{table}" in config.SEARCH_METADATA_RANKED_TABLES


def _metadata_order(select_cols: list[str], preview: Mapping[str, str | None]) -> list[str]:
    """ORDER BY terms (over the content-table alias `_m`) for a table ranked
    on approved metadata: the public date column newest first (a row without
    a date after every dated one — SQLite sorts NULL last on DESC), then the
    title, the URL and every other selected column, ascending.

    `select_cols` is the search select list — resolved public columns only
    (`_search_select_columns`) — so nothing here can name a withheld or
    hidden column. EVERY selected column takes part: two rows that still tie
    are equal in all of them and are served as identical rows, so neither
    the stored row order nor anything else non-public is observable through
    the order.
    """
    date_col = preview.get("date")
    leading = [c for c in (preview.get("title"), preview.get("url")) if c is not None]
    terms: list[str] = []
    if date_col is not None and date_col in select_cols:
        terms.append(f"_m.{_qi(date_col)} DESC")
    for column in dict.fromkeys([*leading, *select_cols]):
        if column != date_col and column in select_cols:
            terms.append(f"_m.{_qi(column)} ASC")
    return terms


def search_param_for(db: str, table: str) -> str:
    """Table-API (legacy) search parameter for `db.table`: `_search`, or
    Datasette's per-column `_search_<column>` when matching is restricted."""
    column = match_column_for(db, table)
    return "_search" if column is None else f"_search_{column}"


def _bm25_weight_literals(db: str, table: str, fts_columns: list[str]) -> list[str]:
    """Validated bm25() weight literals in FTS-INDEX COLUMN ORDER (issue #12).

    Config lookup is `config.SEARCH_BM25_WEIGHTS["<db>.<table>"]`; missing
    columns/tables default to 1.0. Weight values are validated numeric only
    (bool is an int subclass and is explicitly excluded); anything else falls
    back to 1.0 rather than being interpolated — weights are the ONLY
    config-sourced literals in the ranked-search SQL (INJ defense).
    float() then repr keeps each literal unambiguous ("10.0").
    """
    weights = config.SEARCH_BM25_WEIGHTS.get(f"{db}.{table}", {})
    literals: list[str] = []
    for col in fts_columns:
        w = weights.get(col, 1.0)
        if isinstance(w, bool) or not isinstance(w, (int, float)):
            w = 1.0
        literals.append(repr(float(w)))
    return literals


def _snippet_expr(fts_quoted: str) -> str:
    """FTS5 snippet() expression for the `match_context` extract.

    `snippet(<fts>, -1, '', '', ' … ', N)`: column index -1 auto-selects the
    best-matching indexed column; empty before/after markers (no highlight
    markup — the extract is document text, never decorated); ' … ' ellipsis.
    N comes from config.SEARCH_SNIPPET_TOKENS clamped to [1, 64] (the FTS5
    ceiling) so a bad config value can never widen the extract. Every literal
    here is server-controlled — the user query is never part of this
    expression (INJ-05; it travels only as the bound :search_query).

    Quotation-length by design: token cap here, char cap at normalization
    (config.SEARCH_SNIPPET_MAX_CHARS) — the fair-dealing posture that lets
    `match_context` coexist with process-only content policies (the extract
    shows WHY a row matched; it does not redistribute document text).
    """
    tokens = config.SEARCH_SNIPPET_TOKENS
    if not isinstance(tokens, int) or isinstance(tokens, bool):
        tokens = 24
    tokens = max(1, min(64, tokens))
    return f"snippet({fts_quoted}, -1, '', '', ' … ', {tokens})"


def _snippet_subquery(fts_quoted: str, rowid_ref: str, match_target: str | None = None) -> str:
    """Scalar subquery computing `match_context` for ONE already-ranked row.

    snippet() is an FTS5 auxiliary function with the same cursor-context rule
    as bm25() (WR-260829): it cannot sit in a SELECT with a window function,
    an aggregate, or a buffered sort. Rather than computing it for EVERY
    match in the innermost `_hits` level (expensive on the largest corpora —
    snippet tokenizes the column text), the outermost level re-enters the FTS
    index once per surviving top-<n> row: `MATCH :search_query AND rowid = X`
    is a direct full-text query positioned on exactly that row, so snippet()
    is legal and runs at most `per_table_limit` times.
    """
    return (
        f"(SELECT {_snippet_expr(fts_quoted)} FROM {fts_quoted} "
        f"WHERE {match_target or fts_quoted} MATCH :search_query "
        f"AND {fts_quoted}.rowid = {rowid_ref})"
    )


def _snippet_or_null(
    db: str, table: str, fts_quoted: str, rowid_ref: str, match_target: str | None = None
) -> str:
    """`match_context` source expression: the snippet subquery, or a literal
    NULL for tables listed in config.SEARCH_SNIPPET_SUPPRESSED (no reviewed
    text policy — the extract is not even computed upstream). `table` is the
    table whose rows the query returns (the PARENT on the passage path).
    `match_target` is the record path's MATCH left-hand side (`_match_target`)
    so the snippet re-entry is confined to the same column as the hits."""
    if f"{db}.{table}" in config.SEARCH_SNIPPET_SUPPRESSED:
        return "NULL"
    return _snippet_subquery(fts_quoted, rowid_ref, match_target)


def _search_select_columns(
    db: str,
    table: str,
    preview: dict[str, str | None],
) -> list[str]:
    """SELECT-list columns for the ranked-search SQL builders (issue #12).

    Mirrors the legacy `_col=` projection: preview columns in preview-field
    order (skipping unmapped None entries), then citation-placeholder columns
    (sorted) that the (db, table) template needs but the preview doesn't
    carry — the same augmentation as the legacy path (D6.1-02 / Finding #2).
    Deduped; config.HEAVY_COLUMNS is filtered defensively so heavy text can
    NEVER enter the select list (D3-04 defense-in-depth).
    """
    placeholders = citation_input_columns(db, table)
    preview_cols = [c for c in preview.values() if c is not None]
    # PUB-1: a citation input that is not a public column is never selected.
    added = sorted((placeholders - set(preview_cols)) & _approved_columns(db, table, preview))
    select_cols: list[str] = []
    for c in [*preview_cols, *added]:
        if c in config.HEAVY_COLUMNS or c in select_cols:
            continue
        select_cols.append(c)
    return select_cols


def _with_parent_key(select_cols: list[str], parent_key: str | None) -> list[str]:
    """The select list plus the table's declared parent key (SRCH-1).

    The parent key (`PassageSearch.key`) is the ONE column search names
    upstream that need not be a public column: it is the join key the
    passage rollup already uses, selected here so that a passage hit and a
    record hit can be recognised as the same parent record
    (`_fold_passages_into_parents`). It is read privately (`_parent_key`)
    and never reaches a row: `_normalize_search_rows` emits a fixed key set
    and renders the citation from approved columns only.
    """
    if parent_key is None or parent_key in select_cols:
        return select_cols
    return [*select_cols, parent_key]


def _parent_key(value: object) -> int | str | None:
    """A usable parent-key value, or None.

    Usable: an integer or a non-empty string, compared exactly (no
    coercion). A missing, null, boolean, fractional or structured value is
    no identity at all — a hit carrying one is never merged with another.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int) or (isinstance(value, str) and value):
        return value
    return None


def build_bm25_sql(
    db: str,
    table: str,
    fts_table: str,
    fts_columns: list[str],
    preview: dict[str, str | None],
    escaped_query: str,
    per_table_limit: int,
    *,
    parent_key: str | None = None,
) -> tuple[str, dict[str, str]]:
    """Build the per-table BM25-ranked SQL query — pure function (issue #12).

    Returns `(sql, params)` where `params == {"search_query": escaped_query}`
    and the SQL references it ONLY as the bound named parameter
    `:search_query`. INJ-05 / D3-09 invariant, auditable by inspection:
      - The user query string NEVER appears in the SQL text — it travels via
        `params`, bound server-side by sqlite3.
      - The only interpolated identifiers are `table` / `fts_table` /
        column names, all sourced from upstream discovery metadata (NOT from
        user input), and defensively double-quote-escaped via `_qi`.
      - The only interpolated values are the bm25 weights (validated numeric
        — non-numeric config entries fall back to 1.0, bool excluded) and the
        integer LIMIT.

    Shape (three levels — the nesting is LOAD-BEARING, see below):
      SELECT <preview cols + citation-placeholder cols, table-qualified>,
             _ranked._score AS _score, _ranked._total AS _total,
             (SELECT snippet(<fts>, ...) FROM <fts>
              WHERE <fts> MATCH :search_query
                AND <fts>.rowid = _ranked._rid) AS _snippet
      FROM (SELECT _hits._rid AS _rid, _hits._score AS _score,
                   count(*) OVER () AS _total
            FROM (SELECT rowid AS _rid, bm25(<fts>, w1, ...) AS _score
                  FROM <fts> WHERE <fts> MATCH :search_query LIMIT -1) _hits
            ORDER BY _hits._score ASC LIMIT <n>) _ranked
      JOIN <table> ON <table>.rowid = _ranked._rid
      ORDER BY _score ASC LIMIT <n>

    - WHY THE NESTING (WR-260829 / production regression): SQLite FTS5
      auxiliary functions (`bm25`, `snippet`, `highlight`) are only callable
      while the fts5 cursor is positioned on the matched row. Putting a
      WINDOW function (`count(*) OVER ()`) or an AGGREGATE in the SAME
      SELECT as `bm25(...)` forces SQLite to buffer/sort rows first, which
      tears down that cursor context and raises
      `unable to use function bm25 in the requested context` — surfaced by
      Datasette as HTTP 400. The failure is DATA-DEPENDENT: a zero-match
      query never invokes bm25 and returns 200 with an empty row set, so
      the pre-fix shape silently reported "0 hits" for every table that had
      no hits and failed with a 400 for every table that did. bm25() is
      therefore isolated in the innermost `_hits` SELECT, which contains no
      window function, no aggregate, and no join.
    - `LIMIT -1` on `_hits` is not a row cap (it means "no limit" in SQLite);
      it BLOCKS the subquery-flattening optimization, which would otherwise
      merge `_hits` back into the window-function level and re-break the
      bm25 context.
    - Weights are emitted in FTS-INDEX COLUMN ORDER (`fts_columns`), one per
      indexed column — bm25() is positional. Config lookup is
      `config.SEARCH_BM25_WEIGHTS["<db>.<table>"]`; missing columns/tables
      default to 1.0 (the single tuning point lives in config).
    - bm25() returns NEGATIVE scores (best = most negative) → ORDER BY ASC.
    - `count(*) OVER ()` sits at the `_ranked` level, where it sees the FULL
      MATCH result set (window functions are evaluated before LIMIT), giving
      the upstream-total-hits count in the SAME query (no second COUNT
      round-trip). `_one_table` checks `_total` on every row.
    - Only the top-`<n>` rowids reach the JOIN against the content table, so
      the (potentially large) preview/citation columns are materialized for
      at most `per_table_limit` rows — this is what keeps the biggest corpus
      (zeeker-judgements.judgments) inside the fan-out budget.
    - SELECT list mirrors the legacy `_col=` projection: preview columns in
      preview-field order, then citation-placeholder columns (sorted) that
      the template needs but preview doesn't carry — the same augmentation
      as the legacy path (D6.1-02 / Finding #2). config.HEAVY_COLUMNS is
      filtered defensively so heavy text can NEVER enter the select list
      (D3-04 defense-in-depth).

    A table that declares withheld fields (`_metadata_ranked`) gets a
    different middle level — same outer shape, same MATCH, same `_total`:

      SELECT <cols>, NULL AS _score, _ranked._total AS _total, <snippet>
      FROM (SELECT _hits._rid AS _rid, count(*) OVER () AS _total,
                   row_number() OVER (ORDER BY <public columns>) AS _pos
            FROM (SELECT rowid AS _rid FROM <fts>
                  WHERE <fts>.<col> MATCH :search_query) _hits
            JOIN <table> AS _m ON _m.rowid = _hits._rid
            ORDER BY _pos ASC LIMIT <n>) _ranked
      JOIN <table> ON <table>.rowid = _ranked._rid
      ORDER BY _ranked._pos ASC LIMIT <n>

    `bm25()` is not called at all: FTS5 normalises it by the token length of
    the WHOLE indexed row, withheld field included, whatever the weights
    (PUB-1 — tests/tools/test_search_r2_withheld_ranking.py runs the proof
    on a real index). The order is `_metadata_order`: public columns only.
    Every title match is joined to its content row before the limit, which
    is affordable for the feeds this applies to (a few thousand rows each);
    a large table gaining a withheld field should be measured first.
    """
    # Weight literals + SELECT list via the shared helpers (Phase 3 factored
    # them out so build_maxp_sql reuses the exact same INJ-validated logic).
    public_cols = _search_select_columns(db, table, preview)
    select_cols = _with_parent_key(public_cols, parent_key)

    tq = _qi(table)
    fq = _qi(fts_table)
    select_list = ", ".join(f"{tq}.{_qi(c)}" for c in select_cols)
    if _metadata_ranked(db, table):
        n = int(per_table_limit)
        match = _match_target(db, table, fq)
        order = ", ".join(_metadata_order(public_cols, preview))
        hits = f"SELECT rowid AS _rid FROM {fq} WHERE {match} MATCH :search_query"
        ranked = (
            f"SELECT _hits._rid AS _rid, count(*) OVER () AS _total, "  # noqa: S608
            f"row_number() OVER (ORDER BY {order}) AS _pos "
            f"FROM ({hits}) _hits JOIN {tq} AS _m ON _m.rowid = _hits._rid "
            f"ORDER BY _pos ASC LIMIT {n}"
        )
        sql = (
            f"SELECT {select_list}, "  # noqa: S608 — identifiers from upstream metadata only
            f"NULL AS _score, _ranked._total AS _total, "
            f"{_snippet_or_null(db, table, fq, '_ranked._rid', match)} AS _snippet "
            f"FROM ({ranked}) _ranked "
            f"JOIN {tq} ON {tq}.rowid = _ranked._rid "
            f"ORDER BY _ranked._pos ASC LIMIT {n}"
        )
        return sql, {"search_query": escaped_query}
    weight_literals = _bm25_weight_literals(db, table, fts_columns)
    # Zero-arg fallback (fts_columns unknown): bm25(<fts>) uses default 1.0
    # weights — still valid SQL, still relevance-ordered.
    bm25_expr = f"bm25({fq}, {', '.join(weight_literals)})" if weight_literals else f"bm25({fq})"
    n = int(per_table_limit)
    # EVID-1: every MATCH on this index — the hits (and so the score and the
    # `_total` count over them) and the snippet re-entry — goes through the
    # same left-hand side, column-qualified when matching is restricted.
    match = _match_target(db, table, fq)
    # Innermost level: bm25() alone with the fts5 cursor context intact.
    hits = (
        f"SELECT rowid AS _rid, {bm25_expr} AS _score "
        f"FROM {fq} WHERE {match} MATCH :search_query LIMIT -1"
    )
    # Middle level: relevance order + full-match-set count, no bm25 call.
    ranked = (
        f"SELECT _hits._rid AS _rid, _hits._score AS _score, count(*) OVER () AS _total "
        f"FROM ({hits}) _hits ORDER BY _hits._score ASC LIMIT {n}"
    )
    sql = (
        f"SELECT {select_list}, "  # noqa: S608 — identifiers from upstream metadata only
        f"_ranked._score AS _score, _ranked._total AS _total, "
        f"{_snippet_or_null(db, table, fq, '_ranked._rid', match)} AS _snippet "
        f"FROM ({ranked}) _ranked "
        f"JOIN {tq} ON {tq}.rowid = _ranked._rid "
        f"ORDER BY _score ASC LIMIT {n}"
    )
    return sql, {"search_query": escaped_query}


@dataclass(frozen=True)
class FragmentSource:
    """Discovered fragment passage-search source — issue #12 Phase 3.

    Produced by `fragment_sources_for` from config.SEARCH_FRAGMENT_SOURCES +
    upstream discovery metadata; consumed by `build_maxp_sql` /
    `_one_fragment`. All identifier fields come from config or upstream
    discovery metadata — NEVER from user input (they are interpolated into
    SQL via `_qi`; the user query travels only as the bound :search_query).

    `preview` is resolved against the PARENT table's columns — the rows this
    source produces ARE parent rows (database=<db>, table=<parent_table>).
    """

    fragment_table: str  # e.g. "judgments_fragments"
    fragment_fts: str  # e.g. "judgments_fragments_fts"
    fragment_fts_columns: list[str]  # indexed-column ORDER (may be [] — zero-arg bm25)
    parent_table: str  # e.g. "judgments"
    parent_link: str  # fragment column referencing the parent id
    parent_key: str  # parent pk column
    preview: dict[str, str | None]  # resolved against PARENT columns (D4-12)

    @property
    def merge_key(self) -> str:
        """Distinct per-list merge-dict key component (`(db, merge_key)`) so a
        fragment list can never collide with the parent table's own list."""
        return f"{self.fragment_table}→{self.parent_table}"


async def fragment_sources_for(
    db: str,
    *,
    summary: DatabaseSummary | None = None,
    visible: set[str] | None = None,
) -> list[FragmentSource]:
    """Discover fragment passage-search sources for `db` — issue #12 Phase 3.

    Returns [] in "legacy" mode unconditionally: fragment passage search runs
    on the owner-token SQL path only (anonymous `?sql=` is 403 upstream), so
    legacy deployments keep the pre-#12 denylist behavior byte-identical.

    Gates per config.SEARCH_FRAGMENT_SOURCES entry keyed `"<db>.<frag_table>"`:
      1. The fragment table exists in the summary WITH a non-null fts_table
         (the fragment fts index exists upstream — same LOAD-BEARING gate as
         searchable_tables_for gate 1).
      2. The fragment table is in `visible` (respects the hidden flag +
         HIDDEN_TABLES — an operator hiding a fragment table turns its
         passage search off too).
      3. The PARENT table passes the existing gates: present in the summary,
         visible, and preview-resolvable via `resolve_preview_columns` (the
         preview is resolved against the PARENT columns — rows surface as
         parent rows, D4-12/D4-13 coherent).

    Entries failing any gate are skipped (config may safely list sources
    ahead of upstream state). Same request-scoped memoization contract as
    `searchable_tables_for` (#6b / #9): pass `summary` + `visible` in and no
    extra upstream round-trips happen. Iteration follows config-dict order —
    deterministic for tests.

    INJ-05: the `search_fragment_parent_no_preview` log binding exposes
    `database` and `table` only — this function never sees the query string.
    """
    if not config.passage_search_enabled():
        return []
    if summary is None:
        # Through the shared summary cache (one upstream read per database
        # per TTL), like every other reader of `/{db}.json`.
        summary = await _get_database_summary(db)
    assert summary is not None  # for type checkers; always assigned above
    targets = declared_search_targets(db, summary)
    for closed in targets.skipped:
        if closed.channel is Channel.PASSAGE and closed.cause is ChannelClosed.PREVIEW_UNRESOLVABLE:
            log.warning("search_fragment_parent_no_preview", database=db, table=closed.table)
    return [
        f
        for f in targets.passages
        if visible is None or (f.fragment_table in visible and f.parent_table in visible)
    ]


def build_maxp_sql(
    db: str,
    source: FragmentSource,
    escaped_query: str,
    per_table_limit: int,
) -> tuple[str, dict[str, str]]:
    """Build the fragment→parent MaxP rollup SQL — pure function (issue #12 P3).

    Same INJ-05 / D3-09 contract as `build_bm25_sql`, auditable by inspection:
    the user query string travels ONLY via `params` as the bound
    `:search_query`; the only interpolated identifiers are table / fts /
    column names from config + upstream discovery metadata (defensively
    quoted via `_qi`); the only interpolated values are the validated numeric
    bm25 weights and the integer LIMIT.

    Shape (MaxP: best passage per parent document — three levels, the nesting
    is LOAD-BEARING for the same reason as `build_bm25_sql`):
      SELECT p.<parent preview + citation-placeholder cols>,
             _parents._score AS _score, _parents._total AS _total,
             (SELECT snippet(<frag_fts>, ...) FROM <frag_fts>
              WHERE <frag_fts> MATCH :search_query
                AND <frag_fts>.rowid = _parents._best_rid) AS _snippet
      FROM (SELECT fr.<parent_link> AS _pid,
                   MIN(_hits._score) AS _score,
                   _hits._rid AS _best_rid,
                   count(*) OVER () AS _total
            FROM (SELECT rowid AS _rid, bm25(<frag_fts>, w1, ...) AS _score
                  FROM <frag_fts> WHERE <frag_fts> MATCH :search_query
                  LIMIT -1) _hits
            JOIN <frag_table> fr ON fr.rowid = _hits._rid
            GROUP BY fr.<parent_link>
            ORDER BY _score ASC LIMIT <n>) _parents
      JOIN <parent> p ON p.<parent_key> = _parents._pid
      ORDER BY _score ASC LIMIT <n>

    - WHY THE NESTING (WR-260829 / production regression): an FTS5 auxiliary
      function only works while the fts5 cursor sits on the matched row.
      `MIN(bm25(...))` — an AGGREGATE over bm25 — tears that context down and
      raises `unable to use function bm25 in the requested context` (HTTP 400
      via Datasette) for any query that actually matches something; a
      zero-match query never calls bm25 and returns 200/empty, which is what
      made the pre-fix bug read as "0 hits everywhere". bm25() therefore lives
      alone in the innermost `_hits` SELECT and the aggregate consumes its
      plain `_score` column. `LIMIT -1` ("no limit" in SQLite) blocks the
      subquery-flattening optimization that would undo the separation.
    - bm25() is NEGATIVE (best = most negative) → MIN() picks each parent's
      BEST passage score (that's the MaxP), and ORDER BY ASC ranks parents.
    - `_hits._rid AS _best_rid` is a bare column beside the sole MIN()
      aggregate, so SQLite takes it from the row that produced the minimum
      (documented behavior) — the parent's best-matching passage. The
      `_snippet` subquery re-enters the fragment FTS index on that rowid, so
      `match_context` quotes the passage that earned the parent its rank.
    - Grouping is on the FRAGMENT's link column, not the parent pk, so the
      parent table is joined only for the top `<n>` groups.
    - `count(*) OVER ()` runs AFTER grouping and BEFORE LIMIT → the number of
      DISTINCT matched parent documents, surfaced as the per-source upstream
      total under the "<db>.<fragment_table>" key (no second round-trip).
    - Weights come from SEARCH_BM25_WEIGHTS["<db>.<fragment_table>"] in FTS
      column order with 1.0 default — most fragment fts tables index a single
      body column, so the default is the norm. [] → zero-arg bm25(<fts>).
    - SELECT columns resolve against the PARENT table (preview + citation
      placeholders, heavy-filtered) via the shared `_search_select_columns`.
    """
    weight_literals = _bm25_weight_literals(db, source.fragment_table, source.fragment_fts_columns)
    select_cols = _with_parent_key(
        _search_select_columns(db, source.parent_table, source.preview), source.parent_key
    )

    fq = _qi(source.fragment_fts)
    frq = _qi(source.fragment_table)
    pq = _qi(source.parent_table)
    pk = _qi(source.parent_key)
    link = _qi(source.parent_link)
    select_list = ", ".join(f"p.{_qi(c)}" for c in select_cols)
    bm25_expr = f"bm25({fq}, {', '.join(weight_literals)})" if weight_literals else f"bm25({fq})"
    n = int(per_table_limit)
    # Innermost level: bm25() alone with the fts5 cursor context intact.
    hits = (
        f"SELECT rowid AS _rid, {bm25_expr} AS _score "
        f"FROM {fq} WHERE {fq} MATCH :search_query LIMIT -1"
    )
    # Middle level: MaxP rollup per parent + distinct-parent count, no bm25 call.
    parents = (
        f"SELECT fr.{link} AS _pid, MIN(_hits._score) AS _score, "  # noqa: S608
        f"_hits._rid AS _best_rid, "
        f"count(*) OVER () AS _total "
        f"FROM ({hits}) _hits "
        f"JOIN {frq} fr ON fr.rowid = _hits._rid "
        f"GROUP BY fr.{link} "
        f"ORDER BY _score ASC LIMIT {n}"
    )
    sql = (
        f"SELECT {select_list}, "  # noqa: S608 — identifiers from config/upstream metadata only
        f"_parents._score AS _score, _parents._total AS _total, "
        f"{_snippet_or_null(db, source.parent_table, fq, '_parents._best_rid')} AS _snippet "
        f"FROM ({parents}) _parents "
        f"JOIN {pq} p ON p.{pk} = _parents._pid "
        f"ORDER BY _score ASC LIMIT {n}"
    )
    return sql, {"search_query": escaped_query}


def _clean_snippet(raw: object) -> str | None:
    """Normalize a raw upstream `_snippet` value for the `match_context` field.

    Collapses internal whitespace (snippet() preserves source newlines/tabs)
    and applies the config.SEARCH_SNIPPET_MAX_CHARS belt-and-suspenders cap —
    the char-level guarantee that `match_context` stays quotation-length even
    when snippet()'s token budget spans pathologically long tokens. Non-string
    or empty values collapse to None so the row shape stays uniform.
    """
    if not isinstance(raw, str):
        return None
    cleaned = " ".join(raw.split())
    if not cleaned:
        return None
    max_chars = config.SEARCH_SNIPPET_MAX_CHARS
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or max_chars < 1:
        max_chars = 300
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip() + " …"
    return cleaned


def _normalize_search_rows(
    db: str,
    table: str,
    preview: dict[str, str | None],
    raw_rows: list[dict],
    *,
    scored: bool,
) -> list[dict]:
    """Normalize raw upstream rows to the fixed search row shape (D4-12 / D4-21).

    Emits EXACTLY 11 keys per row (Phase 6 extended the original 6-key shape
    with license / license_url / citation per D6-03 + D6-05; issue #12 adds
    `_score`; the match-context feature adds `match_context` — a
    quotation-length FTS5 snippet() extract showing WHY the row matched,
    char-capped via _clean_snippet, None on the legacy path and whenever
    upstream returned no `_snippet`). resolve_preview_columns already filtered HEAVY_COLUMNS at
    resolution time (defense-in-depth — D3-04 / D4-12 / Plan 04-01), so heavy
    columns cannot be inlined here even if upstream returned them. The
    whitelist reshape below naturally strips any extra upstream columns —
    including the SQL path's `_total` window count. Search returns
    preview-only rows (no retrieved_content block), so D6-14 keeps `_policy`
    out of the search response entirely.

    Shared by `_one_table` (table dispatch — `table` is the content table)
    and `_one_fragment` (issue #12 Phase 3 MaxP rollup — `table` is the
    PARENT table; the rows ARE parent rows, so citations and the D4-13
    post-filter resolve against the parent). `scored=True` on the SQL paths
    (raw negative bm25 float — MIN-of-passages on the fragment path);
    `scored=False` keeps `_score: None` on the legacy path so the row shape
    stays uniform.
    """
    normalized: list[dict] = []
    # Hoist per-dispatch values outside the per-row loop — `db` and the bound
    # retrieved_at are constant across every row produced by one dispatch
    # (D6-09: single timestamp per tool call). One license_for_sync /
    # one get_tool_started_at per dispatch, not per row (T-06-13 DoS bound).
    retrieved_at_for_call = get_tool_started_at()
    # MetadataCache binding is guaranteed in production by app.py lifespan; in
    # direct-handler-call unit tests the cache may be unbound — fall back to
    # config.LICENSES so the row-shape contract holds. Mirrors the
    # `_license_pair` helper in core/envelope.py (Plan 06-02 Task 1).
    try:
        license_text, license_url_val = MetadataCache.current().license_for_sync(db)
    except RuntimeError:
        license_text, license_url_val = config.LICENSES.get(db, ("", ""))
    # Fail closed on unreviewed text policy (config.SEARCH_SNIPPET_SUPPRESSED):
    # the key stays present, always null — even if upstream sent a snippet.
    snippet_allowed = f"{db}.{table}" not in config.SEARCH_SNIPPET_SUPPRESSED
    # PUB-1: the citation reads public fields only, as in query_table / fetch
    # — the same columns the request was allowed to name.
    cite_fields = _approved_columns(db, table, preview)
    # PUB-1: a table ranked on approved metadata has no relevance score. The
    # query asks for none (`NULL AS _score`); whatever upstream answers in
    # that column is not served either.
    score_served = scored and not _metadata_ranked(db, table)
    for r in raw_rows:
        title_col = preview.get("title")
        date_col = preview.get("date")
        summary_col = preview.get("summary")
        url_col = preview.get("url")
        raw_score = r.get("_score") if score_served else None
        normalized.append(
            {
                "title": r.get(title_col) if title_col else None,
                "date": r.get(date_col) if date_col else None,
                "summary": r.get(summary_col) if summary_col else None,
                "url": r.get(url_col) if url_col else None,
                "database": db,
                "table": table,
                # Issue #12: raw negative bm25 score (best = most negative);
                # None on the legacy path (no ranking signal upstream) and
                # for a table ranked on approved metadata.
                "_score": float(raw_score) if raw_score is not None else None,
                # Quotation-length snippet() extract showing why the row
                # matched (best-matching indexed column; best passage on the
                # fragment path). None on legacy (no SQL context upstream).
                # This is upstream DOCUMENT TEXT — the envelope's data-not-
                # instructions labeling covers it like every other text field.
                "match_context": (
                    _clean_snippet(r.get("_snippet")) if scored and snippet_allowed else None
                ),
                # D6-03: per-row license + license_url. Empty-string license_url
                # collapses to None for clean wire payload.
                "license": license_text,
                "license_url": license_url_val or None,
                # D6-05/06/07/08: per-row citation. synthesize_citation reads
                # config.CITATION_TEMPLATES[(db, table)] with DEFAULT_CITATION_TEMPLATE
                # fallback; _SafeDict handles None values + injects {retrieved_at}.
                # Underscore-prefixed `_citation` key matches the canonical
                # convention in core/citation.py (avoids collision with
                # upstream columns literally named `citation`).
                "_citation": synthesize_citation(
                    db,
                    table,
                    {k: v for k, v in r.items() if k in cite_fields},
                    retrieved_at_for_call,
                ),
            }
        )
    return normalized


class UncitableRecord(Exception):
    """A search target returned a row with no source locator (EVID-1).

    The target fails (`uncitable_record`): it counts towards `failed_tables`
    and stays out of `upstream_total_hits`. `status` is None — never 400 — so
    an all-uncitable search maps to upstream_unavailable, not invalid_query.
    """

    status: int | None = None


# ---------------------------------------------------------------------------
# SRCH-2 — one outcome per planned target
# ---------------------------------------------------------------------------


class TargetStatus(StrEnum):
    COMPLETED = "completed"
    SKIPPED = "skipped"  # never dispatched
    FAILED = "failed"  # dispatched, no usable answer


class GapReason(StrEnum):
    """Public reason a target did not complete (closed set — the values of
    `core.envelope.CoverageReason`). Chosen from an internal cause by the two
    mappings below; never upstream text."""

    INDEX_MISSING = "index_missing"
    SOURCE_MISSING = "source_missing"
    METADATA_UNAVAILABLE = "metadata_unavailable"
    PREVIEW_UNRESOLVABLE = "preview_unresolvable"
    TIMEOUT = "timeout"
    DEADLINE = "deadline"
    UPSTREAM_ERROR = "upstream_error"
    UNCITABLE_RECORD = "uncitable_record"


class NextAction(StrEnum):
    """What the caller can do about a gap (`core.envelope.CoverageNext`)."""

    QUERY_TABLE = "query_table"
    NARROW_SCOPE = "narrow_scope"
    RETRY_LATER = "retry_later"


# Pre-dispatch skips. An unconfined index is catalog drift: it is reported
# privately (`catalog_drift`) and publicly reads as "no reviewed index".
_SKIP_REASONS: dict[ChannelClosed, GapReason] = {
    ChannelClosed.SOURCE_MISSING: GapReason.SOURCE_MISSING,
    ChannelClosed.INDEX_MISSING: GapReason.INDEX_MISSING,
    ChannelClosed.INDEX_UNCONFINED: GapReason.INDEX_MISSING,
    ChannelClosed.PREVIEW_UNRESOLVABLE: GapReason.PREVIEW_UNRESOLVABLE,
    ChannelClosed.METADATA_UNAVAILABLE: GapReason.METADATA_UNAVAILABLE,
}

# Reasons for which the table itself is still there to be queried directly.
_QUERY_TABLE_HELPS = frozenset({GapReason.INDEX_MISSING, GapReason.PREVIEW_UNRESOLVABLE})


def _next_action(reason: GapReason, queryable: bool) -> NextAction:
    if reason in _QUERY_TABLE_HELPS and queryable:
        return NextAction.QUERY_TABLE
    if reason is GapReason.DEADLINE:
        return NextAction.NARROW_SCOPE
    return NextAction.RETRY_LATER


def _failure_reason(exc: Exception) -> GapReason:
    """Map a dispatch failure to its public reason. Only the exception TYPE
    is read — never its message (which may carry upstream text or a URL)."""
    if isinstance(exc, UncitableRecord):
        return GapReason.UNCITABLE_RECORD
    if isinstance(exc, QueryTimeoutError):
        return GapReason.TIMEOUT
    return GapReason.UPSTREAM_ERROR


@dataclass(frozen=True)
class TargetOutcome:
    """What happened to ONE planned target. Every planned target ends in
    exactly one of these.

    - completed: `hits` is upstream's match count (None when upstream did not
      report one, or its answer contradicts it), `fetched` the rows this
      target returned, `capped` whether upstream said its response was
      truncated or continues.
    - skipped / failed: `reason` and `next` are set; `hits` is None (a gap is
      never a zero). `http_status` is the upstream status of a failed
      dispatch when one was received (internal — used only to tell an
      all-400 invalid query from an outage).
    """

    target: PlanTarget
    status: TargetStatus
    hits: int | None = None
    reason: GapReason | None = None
    next: NextAction | None = None
    http_status: int | None = None
    fetched: int = 0
    capped: bool = False
    total_key: str | None = None

    @property
    def completed(self) -> bool:
        return self.status is TargetStatus.COMPLETED


@dataclass(frozen=True)
class Hit:
    """One merged search row and the plan target that produced it.

    `row` is the dict that is served. `target` says which collection, public
    table and channel the row came from (for a row fused from several lists,
    the list where it ranked best — the row `_rrf_merge` kept).
    """

    row: dict
    target: PlanTarget


@dataclass(frozen=True)
class SearchRun:
    """The result of executing one resolved plan.

    `outcomes` has exactly one entry per planned target, in plan order.
    `hits` are the merged rows (at most `limit`), each with its target.
    `clipped` is True when the merge had more candidate rows than `limit`.
    """

    hits: tuple[Hit, ...]
    outcomes: tuple[TargetOutcome, ...]
    clipped: bool

    @property
    def completed(self) -> tuple[TargetOutcome, ...]:
        return tuple(o for o in self.outcomes if o.completed)

    @property
    def gaps(self) -> tuple[TargetOutcome, ...]:
        return tuple(o for o in self.outcomes if not o.completed)

    @property
    def upstream_total_hits(self) -> dict[str, int]:
        """Known totals of completed, publicly named targets — in dispatch
        order (deterministic; independent of which target answered first)."""
        return dict(self._totals)

    # Filled by execute_plan in dispatch order.
    _totals: tuple[tuple[str, int], ...] = ()

    @property
    def limited(self) -> bool:
        """True unless the server can establish that every hit was returned."""
        return self.clipped or any(
            o.capped or o.hits is None or o.hits > o.fetched for o in self.completed
        )


@dataclass
class _Answer:
    """What one dispatched target came back with."""

    rows: list[dict] | None = None
    total: int | None = None
    fetched: int = 0
    capped: bool = False
    error: Exception | None = None
    # SRCH-1: the parent-key value of each row (same order as `rows`), when
    # the target was asked for it. Private — never copied into a row.
    parent_keys: list[int | str | None] | None = None


def _as_count(value: object, fetched: int) -> int | None:
    """An upstream match count, or None when it is unknown.

    Unknown: upstream did not report one (a count that timed out upstream is
    null — never zero), or reported one that cannot be true — not an integer,
    negative, or smaller than the `fetched` rows the same answer returned.
    An unknown count keeps the usable rows; it is reported as null in
    coverage, left out of `upstream_total_hits`, and sets `limited`.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or value < fetched:
        return None
    return value


def _window_count(raw_rows: list[dict]) -> int | None:
    """The SQL paths' match count: the `_total` window count, which upstream
    computes once and repeats on EVERY returned row.

    It is a count only when every row carries the same valid integer
    (`_as_count`: an int, not a bool, not negative, not below the rows
    returned). A row that disagrees, or has no usable `_total`, makes the
    count unknown — the answer contradicts itself, so no row's figure can be
    trusted. No row at all means the query matched nothing: a true zero.
    """
    if not raw_rows:
        return 0
    fetched = len(raw_rows)
    counts = {_as_count(r.get("_total"), fetched) for r in raw_rows}
    # `_as_count` returns only real ints or None, so equal set members are
    # the same integer (never True/1 or 2.0/2 collapsing into one).
    if len(counts) != 1:
        return None
    return counts.pop()


def _continues(result: dict) -> bool:
    """True when the upstream answer says more rows exist beyond the ones it
    returned: a `next` continuation that is anything but null or empty. A
    malformed value counts too — it cannot establish that everything was
    returned. Only its presence is read, never its content."""
    token = result.get("next")
    return token is not None and token != ""


def _count_and_cap(result: dict, raw_rows: list[dict], *, window: bool) -> tuple[int | None, bool]:
    """`(match count or None, capped)` for one upstream answer (SRCH-2).

    A count is reported only when everything in the answer agrees with it:

    - `window=True` (SQL paths): the per-row window count, checked on every
      row (`_window_count`);
    - `window=False` (table API): `filtered_table_rows_count`, which is null
      when upstream's own count timed out — unknown, not zero;
    - a continuation (`_continues`) means more results exist, so a count
      that is not larger than the rows returned is contradicted and unknown.

    `capped` is True when upstream truncated the answer or offered a
    continuation: the rows are kept, and the search is `limited`.
    """
    fetched = len(raw_rows)
    if window:
        total = _window_count(raw_rows)
    else:
        total = _as_count(result.get("filtered_table_rows_count"), fetched)
    more = _continues(result)
    if more and total is not None and total <= fetched:
        total = None
    return total, bool(result.get("truncated")) or more


def _answer_rows(result: object) -> list[dict] | None:
    """The rows of an upstream search answer, or None when it is not one.

    A search answer is an object whose `rows` is a list of objects and which
    is not an upstream error payload (`"ok": false`, or a non-empty `error`).
    An HTTP 200 carrying an error body, or a missing, null or otherwise
    wrong-shaped `rows`, is NOT an empty result: the target fails instead of
    completing with zero hits, and instead of escaping the worker (SRCH-2
    totality). Only `{"rows": []}` is a legitimate zero. The upstream `error`
    text is never read beyond its truthiness.
    """
    if not isinstance(result, dict):
        return None
    if result.get("ok") is False or result.get("error"):
        return None
    rows = result.get("rows")
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return None
    return rows


def _normalized_rows(
    db: str, table: str, preview: dict, raw_rows: list[dict], *, scored: bool
) -> list[dict] | None:
    """`_normalize_search_rows`, or None when a row value has the wrong type
    (a non-numeric score, a url that is not a string). Such an answer fails
    its own target instead of breaking the merge (SRCH-2 totality)."""
    try:
        rows = _normalize_search_rows(db, table, preview, raw_rows, scored=scored)
    except (TypeError, ValueError):
        return None
    if not all(r["url"] is None or isinstance(r["url"], str) for r in rows):
        return None
    return rows


async def _one_table(
    item: ResolvedTarget,
    escaped: str,
    per_table_limit: int,
    answers: dict[PlanTarget, _Answer],
    sem: anyio.Semaphore,
) -> None:
    """Single per-table FTS dispatch — never raises (D4-07 / INJ-05).

    Issue #12 Phase 1: dual dispatch. When `config.SEARCH_RANKING` is not
    "legacy" AND the target carries FTS index columns, dispatch goes through
    the owner-token SQL path (`build_bm25_sql` + `execute_sql`) and rows are
    BM25-ordered with a float `_score`. Otherwise the legacy table-view
    `_search=` dispatch runs UNCHANGED (metadata date order) and `_score` is
    None — row shape is uniform either way.

    The answer (rows + total, or the failure) is recorded under the target.
    A task cancelled by the budget records nothing; `execute_plan` turns the
    missing answer into a failure. The log binding exposes `database`,
    `table`, and `error_class` only — the query string is NEVER bound
    (INJ-05 / D4-07).
    """
    assert item.record is not None
    db, table, preview = item.target.database, item.record.table, item.record.preview
    fts_columns = list(item.record.fts_columns)
    # Issue #12: SQL-path gate. The flag alone is not enough — the index
    # columns must be known (defensive fall-back to legacy otherwise).
    use_sql = config.SEARCH_RANKING != "legacy" and bool(fts_columns)
    try:
        async with sem:
            if use_sql:
                # BM25-ranked SQL path (issue #12). The user query travels
                # ONLY as the bound :search_query named parameter — see
                # build_bm25_sql's INJ-05 contract.
                sql, sql_params = build_bm25_sql(
                    db,
                    table,
                    item.record.fts_table,
                    fts_columns,
                    preview,
                    escaped,
                    per_table_limit,
                    parent_key=item.record.parent_key,
                )
                result = await DatasetteClient.current().execute_sql(db, sql, sql_params)
            else:
                # Legacy table-view dispatch — byte-identical to pre-#12.
                # Build dispatch params: ordered list-of-tuples for httpx.
                # `_shape=objects` is prepended automatically by
                # DatasetteClient.get_table_rows. `_col` projection skips any
                # preview field whose resolved column is None (D4-12 —
                # date/summary may legitimately be unmapped).
                # D6.1-02 / Finding #2: transparent citation-column
                # augmentation — add the citation-template columns the
                # preview does not carry so synthesize_citation has values;
                # the normalize step emits only the fixed key set, so the
                # augmented columns never reach the row top level.
                search_placeholders = citation_input_columns(db, table)
                search_preview_cols = {c for c in preview.values() if c is not None}
                search_added_columns = (
                    search_placeholders - search_preview_cols
                ) & _approved_columns(db, table, preview)  # PUB-1: public columns only
                params: list[tuple[str, str]] = [
                    # `_search`, or `_search_<column>` when matching is
                    # restricted to one approved column (EVID-1).
                    (search_param_for(db, table), escaped),
                    ("_size", str(per_table_limit)),
                    *[("_col", c) for c in preview.values() if c is not None],
                    *[("_col", c) for c in sorted(search_added_columns)],
                ]
                result = await DatasetteClient.current().get_table_rows(db, table, params)
    except (UpstreamCallFailed, ValueError) as exc:
        # ValueError: the answer was not JSON, or the request could not be
        # encoded. Either way this target has no usable answer.
        answers[item.target] = _Answer(error=exc)
        log.warning(
            "search_table_failed",
            database=db,
            table=table,
            error_class=type(exc).__name__,
        )
        return
    raw_rows = _answer_rows(result)
    if raw_rows is None:
        answers[item.target] = _Answer(error=UpstreamCallFailed("unexpected upstream shape"))
        return
    # EVID-1: a row that cannot be cited fails this target explicitly.
    if _uncitable(db, table, raw_rows, table):
        answers[item.target] = _Answer(error=UncitableRecord())
        return
    # Issue #12: the SQL endpoint has no filtered_table_rows_count;
    # `count(*) OVER ()` in build_bm25_sql computed the full MATCH count
    # BEFORE LIMIT, on every returned row. The table API reports
    # filtered_table_rows_count (04-RESEARCH Probe 6). Either is a count only
    # when the whole answer agrees with it (`_count_and_cap`).
    total, capped = _count_and_cap(result, raw_rows, window=use_sql)
    rows = _normalized_rows(db, table, preview, raw_rows, scored=use_sql)
    if rows is None:
        answers[item.target] = _Answer(error=UpstreamCallFailed("unexpected upstream shape"))
        return
    key_column = item.record.parent_key if use_sql else None
    answers[item.target] = _Answer(
        rows=rows,
        total=total,
        fetched=len(raw_rows),
        capped=capped,
        parent_keys=(
            None if key_column is None else [_parent_key(r.get(key_column)) for r in raw_rows]
        ),
    )


async def _one_fragment(
    item: ResolvedTarget,
    escaped: str,
    per_table_limit: int,
    answers: dict[PlanTarget, _Answer],
    sem: anyio.Semaphore,
) -> None:
    """Single fragment-source MaxP dispatch — never raises (issue #12 Phase 3).

    SQL-path only (there is no legacy fallback for fragments). Runs inside
    the SAME per-call semaphore + budget as the table dispatches.

    Rows are normalized as PARENT rows (database=db, table=parent_table) via
    the shared `_normalize_search_rows`, so the D4-13 post-filter, per-row
    citations, and the RRF url-identity dedup stay coherent.

    INJ-05 / D4-07: same failure contract as `_one_table`; the log binding
    exposes `database`, `table` (the fragment table — the failing query
    target; it stays in the private log) and `error_class` only.
    """
    assert item.passage is not None
    db, source = item.target.database, item.passage
    try:
        async with sem:
            # The user query travels ONLY as the bound :search_query named
            # parameter — see build_maxp_sql's INJ-05 contract.
            sql, sql_params = build_maxp_sql(db, source, escaped, per_table_limit)
            result = await DatasetteClient.current().execute_sql(db, sql, sql_params)
    except (UpstreamCallFailed, ValueError) as exc:
        # ValueError: the answer was not JSON, or the request could not be
        # encoded. Either way this target has no usable answer.
        answers[item.target] = _Answer(error=exc)
        log.warning(
            "search_table_failed",
            database=db,
            table=source.fragment_table,
            error_class=type(exc).__name__,
        )
        return
    raw_rows = _answer_rows(result)
    if raw_rows is None:
        answers[item.target] = _Answer(error=UpstreamCallFailed("unexpected upstream shape"))
        return
    if _uncitable(db, source.parent_table, raw_rows, source.fragment_table):
        answers[item.target] = _Answer(error=UncitableRecord())
        return
    # `count(*) OVER ()` in build_maxp_sql runs after GROUP BY and before
    # LIMIT → the number of DISTINCT matched parent documents, on every
    # returned row (no row = the query matched nothing). Checked on every
    # row, like the record path (`_count_and_cap`).
    total, capped = _count_and_cap(result, raw_rows, window=True)
    rows = _normalized_rows(db, source.parent_table, source.preview, raw_rows, scored=True)
    if rows is None:
        answers[item.target] = _Answer(error=UpstreamCallFailed("unexpected upstream shape"))
        return
    answers[item.target] = _Answer(
        rows=rows,
        total=total,
        fetched=len(raw_rows),
        capped=capped,
        parent_keys=[_parent_key(r.get(source.parent_key)) for r in raw_rows],
    )


def _uncitable(db: str, row_table: str, raw_rows: list[dict], target_table: str) -> bool:
    """True when any row of `row_table` lacks its declared citation locator
    (config.CITATION_LOCATOR_COLUMNS). The log binds identifiers and the
    error class only — never row content or the query (INJ-05)."""
    if not any(citation_locator_missing(db, row_table, r) for r in raw_rows):
        return False
    log.warning(
        "search_table_failed",
        database=db,
        table=target_table,
        error_class=UncitableRecord.__name__,
    )
    return True


def _primary_first_on_ties(round_rows: list[dict]) -> list[dict]:
    """One round of a round-robin merge with its exact ties settled (SRCH-1).

    The rows of a round hold the same rank in their own lists. Among those
    that also share a non-null URL and an equal, non-null score — an exact
    tie at one document — the primary record (a table in
    config.SEARCH_PRIMARY_SOURCE_TABLES: a court's, regulator's, agency's or
    Parliament's own) is listed before rows written about it. Only the tied
    rows exchange slots; every other row keeps its place, and tied rows of
    the same kind keep their relative order. It is the same preference
    `_rrf_merge` applies to an exact fused-score tie at one URL.

    No score is no tie: legacy rows (`_score` None) are never reordered, so
    the 3171d2f order is kept exactly. Unequal scores are not a tie either —
    scores of different tables are not otherwise compared.
    """
    ties: dict[tuple[str, float], list[int]] = {}
    for slot, row in enumerate(round_rows):
        url, score = row.get("url"), row.get("_score")
        if url is not None and score is not None:
            ties.setdefault((url, score), []).append(slot)
    if all(len(slots) < 2 for slots in ties.values()):
        return round_rows
    primary = config.SEARCH_PRIMARY_SOURCE_TABLES
    out = list(round_rows)
    for slots in ties.values():
        if len(slots) < 2:
            continue
        tied = sorted(
            (round_rows[slot] for slot in slots),
            key=lambda r: f"{r.get('database')}.{r.get('table')}" not in primary,
        )
        for slot, row in zip(slots, tied, strict=True):
            out[slot] = row
    return out


def _round_robin_merge(
    rows_by_table: dict[tuple[str, str], list[dict]],
    limit: int,
) -> list[dict]:
    """Round-robin merge per D4-05 — iterate per-table lists in insertion order.

    `rows_by_table` insertion order is preserved per Python 3.7+ dict ordering;
    the caller (`fan_out_search`) seeds the dict with the `target_tables` order
    so the handler's alphabetical-DB / metadata-order-within-DB sequence
    survives the merge.

    Exhausted tables (lists shorter than the longest) are skipped silently —
    `zip_longest` yields `None` for missing positions. Within a round, an
    exact tie at one URL lists the primary record first
    (`_primary_first_on_ties`) — settled before the limit is applied, so a
    clip can never keep the derived row and drop the record it is about.
    Stops at `limit` rows for early-exit safety; the orchestrator slices again
    post-merge as belt-and-suspenders.
    """
    out: list[dict] = []
    for col in zip_longest(*rows_by_table.values()):
        for row in _primary_first_on_ties([r for r in col if r is not None]):
            out.append(row)
            if len(out) >= limit:
                return out
    return out


def _rrf_merge(
    rows_by_table: dict[tuple[str, str], list[dict]],
    limit: int,
    k: int = 60,
    *,
    parent_of: Mapping[int, int | str | None] | None = None,
) -> list[dict]:
    """Reciprocal Rank Fusion merge — issue #12 Phase 2 (SEARCH_RANKING="bm25_rrf").

    Input lists are already relevance-ordered per table (BM25 ascending — the
    SQL path's ORDER BY _score ASC). For each row, rank_L is its 1-based
    position within its own list; the fused score of a document is
    Σ 1/(k + rank_L) over every list it appears in (classic RRF, k=60 default
    per the original Cormack/Clarke/Buettcher formulation).

    Document identity ACROSS lists is the row's `url` value when non-null —
    the same document can surface from multiple lists (critical once Phase 3
    adds fragment lists), and a doc appearing in several lists accumulates
    contributions from each, ranking it higher. EVID-1: with
    config.SEARCH_RRF_SEPARATE_SOURCES on (default) the identity is
    (fusion group, url) — the group is the row's own table unless the catalog
    declares otherwise — so a passage fuses into its parent record while
    different tables (a summary and the judgment it links to) never fuse;
    off restores the URL-only identity exactly. Rows with a null `url` are
    their own identity (keyed by object id — an int, so it can never collide
    with a str url key) and NEVER merge with anything. Within ONE list, only
    the first row with a given url takes part in fusion for tables listed in
    config.SEARCH_RRF_DISTINCT_WITHIN_LIST; later rows of the same list
    sharing that url are distinct records and keep their own identity
    (EVID-1: a shared URL alone does not make two records one). Every other
    list fuses repeated urls as before.

    SRCH-1 (second review, R02): `parent_of` maps `id(row)` → the row's
    parent-key value for every row of a list that was asked for its declared
    parent key (a passage list, and the record list of a table that declares
    one). With the switch on, such a row's identity is (fusion group, parent
    key) instead of the URL: a passage fuses into its record only when both
    are the SAME parent record, and two records published at one URL are
    never one document, within a list or across lists. A row whose key is
    unusable (None) is its own identity — there is no fallback to the URL.
    Rows not in `parent_of` (tables with no declared parent key, and every
    direct caller) keep the URL identity above. Off = the 3171d2f URL-only
    identity, exactly: `parent_of` is ignored.

    When duplicates merge, the KEPT row is the one from the list where the
    doc ranked best (lowest rank; first-encountered wins exact rank ties via
    the strict `<` comparison), while score contributions from ALL lists sum.

    Output is sorted by fused score DESC with a deterministic tie-break on
    (url, database, table) ascending — stable ordering for tests regardless
    of task-completion order upstream. Each output row gains the
    `_fused_score` float (higher = better; underscore prefix marks it
    internal-ish per the resolved issue #12 open question 2 — exposed,
    underscore-prefixed, same convention as `_score` / `_citation`). Rows are
    sliced to `limit` AFTER fusion so dedup cannot under-fill the page.
    """
    # identity → {"row": best-ranked row, "score": running RRF sum,
    #             "best_rank": best (lowest) rank seen for this doc}
    fused: dict[object, dict] = {}
    # EVID-1 / SRCH-1: with the switch on (default) a URL identifies a record
    # only within its fusion group (config.SEARCH_RRF_FUSION_KEYS — by
    # default the row's own table, so a passage still fuses into its parent
    # record but a summary never fuses into the judgment it links to). Off =
    # the 3171d2f URL-only identity, exactly.
    separate = config.SEARCH_RRF_SEPARATE_SOURCES
    groups = config.SEARCH_RRF_FUSION_KEYS
    for (list_db, list_table), rows in rows_by_table.items():
        distinct = f"{list_db}.{list_table}" in config.SEARCH_RRF_DISTINCT_WITHIN_LIST
        seen_in_list: set[str] = set()
        for rank, row in enumerate(rows, start=1):
            url = row.get("url")
            # Null-url rows key on id(row) (int) — disjoint from str url keys,
            # so they can never merge with a url'd row or with each other.
            # For declared tables a URL repeated within the same list is a
            # different record and keeps its own identity (fusion stays
            # ACROSS lists only).
            if separate and parent_of is not None and id(row) in parent_of:
                # A keyed row: the parent record itself is the identity. The
                # 3-tuple can never equal a (group, url) pair.
                parent = parent_of[id(row)]
                key = f"{row.get('database')}.{row.get('table')}"
                identity: object = (
                    id(row) if parent is None else (groups.get(key, key), "parent", parent)
                )
            elif url is None or (distinct and url in seen_in_list):
                identity = id(row)
            else:
                if separate:
                    key = f"{row.get('database')}.{row.get('table')}"
                    identity = (groups.get(key, key), url)
                else:
                    identity = url
                seen_in_list.add(url)
            contribution = 1.0 / (k + rank)
            entry = fused.get(identity)
            if entry is None:
                fused[identity] = {"row": row, "score": contribution, "best_rank": rank}
            else:
                entry["score"] += contribution
                if rank < entry["best_rank"]:
                    entry["row"] = row
                    entry["best_rank"] = rank
    if separate:
        # Same order as below, except that an exact score tie at one URL
        # lists the primary record (a court's, regulator's, agency's or
        # Parliament's own) before rows written about it (SRCH-1).
        primary = config.SEARCH_PRIMARY_SOURCE_TABLES
        ordered = sorted(
            fused.values(),
            key=lambda e: (
                -e["score"],
                e["row"].get("url") or "",
                f"{e['row'].get('database')}.{e['row'].get('table')}" not in primary,
                e["row"].get("database") or "",
                e["row"].get("table") or "",
            ),
        )
    else:
        ordered = sorted(
            fused.values(),
            key=lambda e: (
                -e["score"],
                e["row"].get("url") or "",
                e["row"].get("database") or "",
                e["row"].get("table") or "",
            ),
        )
    out: list[dict] = []
    for entry in ordered[:limit]:
        row = entry["row"]
        # 11th row key on the bm25_rrf merge path (module docstring documents
        # the 10-key base shape from _one_table). Rows are freshly normalized
        # per call — in-place attach is safe.
        row["_fused_score"] = entry["score"]
        out.append(row)
    return out


def _fold_passages_into_parents(
    order: Sequence[ResolvedTarget],
    lists: dict[tuple[str, str], list[dict]],
    parent_of: Mapping[int, int | str | None],
) -> None:
    """SRCH-1: a passage hit and its own parent record are ONE piece of
    evidence. Folds them, in place, before a round-robin merge.

    Identity is the parent record itself: the same database, the same public
    table and the same declared parent key (`parent_of`: `id(row)` → the
    row's parent-key value, private to the merge) — and only between a
    table's record list and that table's OWN passage list. A shared URL is
    never an identity: two chapters published at one URL are two records,
    and rows of different tables that share a URL (a judgment and a case
    note about it) are different evidence. A row with no usable key is
    never folded — there is no fallback to the URL — and neither are two
    rows of one list.

    The copy that ranked better in its own list is kept, with its own
    snippet; an exact rank tie keeps the primary record. The other copy is
    removed, so its merge slot goes to the next row. Called before the limit
    is applied, so `clipped` counts evidence, not copies.
    """
    for item in order:
        if item.passage is None:
            continue
        db = item.target.database
        passage_key = (db, item.passage.merge_key)
        record_key = (db, item.passage.parent_table)
        records, passages = lists.get(record_key), lists.get(passage_key)
        if not records or not passages:
            continue
        record_rank: dict[int | str, int] = {}
        for rank, row in enumerate(records):
            key = parent_of.get(id(row))
            if key is not None:
                record_rank.setdefault(key, rank)
        drop_records: set[int] = set()
        kept_passages: list[dict] = []
        folded: set[int | str] = set()
        for rank, row in enumerate(passages):
            key = parent_of.get(id(row))
            if key is None or key not in record_rank or key in folded:
                kept_passages.append(row)
                continue
            folded.add(key)
            if rank < record_rank[key]:
                kept_passages.append(row)
                drop_records.add(record_rank[key])
        lists[passage_key] = kept_passages
        if drop_records:
            lists[record_key] = [r for i, r in enumerate(records) if i not in drop_records]


def _list_key(item: ResolvedTarget) -> tuple[str, str]:
    """Merge-input key of an executable target: `(db, table)` for a record
    list, `(db, "<fragment>→<parent>")` for a passage list — distinct, so a
    passage list can never collide with its parent table's own list."""
    if item.record is not None:
        return (item.target.database, item.record.table)
    assert item.passage is not None
    return (item.target.database, item.passage.merge_key)


async def execute_plan(
    escaped_query: str,
    resolved: Sequence[ResolvedTarget],
    order: Sequence[ResolvedTarget],
    limit: int,
    *,
    budget_s: float | None = None,
    on_target_done: Callable[[], None] | None = None,
) -> SearchRun:
    """Dispatch the executable targets of a resolved plan and account for
    EVERY planned target (D4-05 / D4-06 / D4-18, SRCH-2).

    `resolved` is the whole plan in plan order (one entry per planned
    target); `order` is its executable subset in dispatch order
    (`dispatch_order`). Targets run concurrently under
    config.SEARCH_FAN_OUT_CONCURRENCY, in the "search" upstream class, for at
    most `budget_s` seconds (default config.SEARCH_FAN_OUT_TIMEOUT_S) and
    never past the request deadline less the merge reserve (PERF-1).
    `on_target_done` is called once per dispatched target when it stops —
    answered, failed or cancelled — so the caller can give that target's
    admission permit back at once.

    Totality is structural: the outcomes are built by iterating the frozen
    plan, and each planned target takes exactly one branch —

      closed before dispatch            → skipped  (reason from the cause)
      dispatched, answer recorded       → completed, or failed (by error type)
      dispatched, no answer by the end  → failed / deadline

    The last branch is the WR-260829 guarantee: a target cancelled by the
    budget is a failure, never a zero, and never looks like an FTS5 syntax
    error (its `http_status` is None).

    NEVER raises; the handler maps the outcomes to a response or an error.
    INJ-05: the query string is never bound in any log line.
    """
    answers: dict[PlanTarget, _Answer] = {}
    # Per-call fan-out cap; the PROCESS-WIDE bound (PERF-1) is the upstream
    # limiter inside the lifespan client. Every dispatch waits for a slot
    # INSIDE the budget, so a target still queued when the budget expires is
    # cancelled and gets the deadline outcome below. The budget is also the
    # deadline the workers see: a retry back-off never sleeps past it.
    sem = anyio.Semaphore(config.SEARCH_FAN_OUT_CONCURRENCY)
    fan_out_s = deadline.clamp(
        config.SEARCH_FAN_OUT_TIMEOUT_S if budget_s is None else budget_s,
        reserve=config.SEARCH_MERGE_RESERVE_S,
    )

    async def run_target(item: ResolvedTarget) -> None:
        worker = _one_table if item.record is not None else _one_fragment
        try:
            await worker(item, escaped_query, limit, answers, sem)
        finally:
            if on_target_done is not None:
                on_target_done()

    with upstream_work_class(SEARCH), deadline.budget(fan_out_s):
        async with anyio.create_task_group() as tg:
            for item in order:
                tg.start_soon(run_target, item)

    # One outcome per planned target, by iterating the plan.
    outcomes: list[TargetOutcome] = []
    for item in resolved:
        target = item.target
        if item.closed is not None:
            reason = _SKIP_REASONS[item.closed]
            outcomes.append(
                TargetOutcome(
                    target,
                    TargetStatus.SKIPPED,
                    reason=reason,
                    next=_next_action(reason, item.queryable),
                )
            )
            continue
        answer = answers.get(target)
        if answer is None:
            outcomes.append(
                TargetOutcome(
                    target,
                    TargetStatus.FAILED,
                    reason=GapReason.DEADLINE,
                    next=_next_action(GapReason.DEADLINE, item.queryable),
                )
            )
        elif answer.error is not None:
            reason = _failure_reason(answer.error)
            outcomes.append(
                TargetOutcome(
                    target,
                    TargetStatus.FAILED,
                    reason=reason,
                    next=_next_action(reason, item.queryable),
                    http_status=getattr(answer.error, "status", None),
                )
            )
        else:
            outcomes.append(
                TargetOutcome(
                    target,
                    TargetStatus.COMPLETED,
                    hits=answer.total,
                    fetched=answer.fetched,
                    capped=answer.capped,
                    total_key=item.total_key,
                )
            )
    assert len(outcomes) == len(resolved), "every planned target has exactly one outcome"
    by_target = {o.target: o for o in outcomes}
    cancelled = sum(1 for o in outcomes if o.reason is GapReason.DEADLINE)
    if cancelled:
        log.warning(
            "search_fan_out_budget_exceeded",
            dispatched=len(order),
            cancelled=cancelled,
            budget_s=round(fan_out_s, 3),
        )

    # Merge inputs in dispatch order (deterministic round-robin slots and RRF
    # tie-breaks). A target with no rows contributes an empty list.
    lists: dict[tuple[str, str], list[dict]] = {}
    origin: dict[int, PlanTarget] = {}
    # id(row) → its parent-key value (None when unusable), for every row of
    # a list that was asked for the key. Kept beside the rows, never in
    # them: the rows are the dicts that are served.
    parent_of: dict[int, int | str | None] = {}
    totals: list[tuple[str, int]] = []
    for item in order:
        answer = answers.get(item.target)
        rows = answer.rows if answer is not None and answer.rows is not None else []
        lists[_list_key(item)] = rows
        for row in rows:
            origin[id(row)] = item.target
        if answer is not None and answer.parent_keys is not None:
            for row, key in zip(rows, answer.parent_keys, strict=True):
                parent_of[id(row)] = key
        outcome = by_target[item.target]
        if outcome.completed and outcome.hits is not None and item.total_key is not None:
            totals.append((item.total_key, outcome.hits))

    # Issue #12 Phase 2: merge-strategy dispatch. RRF only makes sense when
    # the per-table lists are relevance-ordered (the bm25_rrf SQL path);
    # "bm25" keeps round-robin by design and "legacy" is the pre-#12
    # baseline. The merges are asked for every candidate so the number they
    # would have returned is known; the first `limit` rows are what they
    # return when asked for `limit` directly.
    if config.SEARCH_RANKING == "bm25_rrf":
        candidates = sum(len(rows) for rows in lists.values())
        merged = _rrf_merge(lists, max(candidates, limit), parent_of=parent_of)
    else:
        # Round-robin has no fusion step: fold a passage into its own parent
        # record first, so one judgment is one row and one result slot.
        _fold_passages_into_parents(order, lists, parent_of)
        candidates = sum(len(rows) for rows in lists.values())
        merged = _round_robin_merge(lists, max(candidates, limit))
    return SearchRun(
        hits=tuple(Hit(row=row, target=origin[id(row)]) for row in merged[:limit]),
        outcomes=tuple(outcomes),
        clipped=len(merged) > limit,
        _totals=tuple(totals),
    )


async def fan_out_search(
    escaped_query: str,
    target_tables: list[tuple[str, str, dict[str, str | None]]],
    per_table_limit: int,
    fts_info: dict[tuple[str, str], tuple[str, list[str]]] | None = None,
    fragment_sources: list[tuple[str, FragmentSource]] | None = None,
) -> tuple[list[dict], dict[str, int], int, list[int | None]]:
    """Table-list view of `execute_plan` (the pre-plan call shape).

    The search tool builds a plan and calls `execute_plan`. This adapter
    keeps the older signature for callers that hold explicit table lists:
    it wraps each table (and, outside "legacy", each fragment source) in an
    executable target, runs the same executor, and returns

        (merged_rows, upstream_total_hits, failed_tables, failure_statuses)

    - `upstream_total_hits`: `"<db>.<table>"` (`"<db>.<fragment_table>"` for a
      passage source) → upstream count, for targets that completed with a
      known count.
    - `failed_tables`: targets that did not complete — an upstream failure, an
      uncitable record, or still in flight when the budget expired.
    - `failure_statuses`: the upstream HTTP status of each failure (`None`
      for transport failures and budget-cancelled targets), so a timeout can
      never be read as an all-400 syntax error.

    NEVER raises.
    """
    items: list[ResolvedTarget] = []
    # Parent-key column per (db, parent table) that has a passage source in
    # this call — the same rule `declared_search_targets` applies.
    key_columns = (
        {(db, s.parent_table): s.parent_key for db, s in fragment_sources or []}
        if config.passage_search_enabled() and _record_key_read(True)
        else {}
    )
    for db, table, preview in target_tables:
        fts_table, fts_columns = (fts_info or {}).get((db, table), ("", []))
        items.append(
            ResolvedTarget(
                PlanTarget("", db, table, Channel.RECORD),
                record=RecordTarget(
                    table,
                    preview,
                    fts_table,
                    tuple(fts_columns),
                    parent_key=key_columns.get((db, table)),
                ),
                total_key=f"{db}.{table}",
            )
        )
    # Defensive legacy gate: a direct caller passing fragment sources must
    # not trigger the (owner-token-only) SQL path in legacy mode.
    if config.passage_search_enabled():
        for db, source in fragment_sources or []:
            items.append(
                ResolvedTarget(
                    PlanTarget("", db, source.parent_table, Channel.PASSAGE),
                    passage=source,
                    total_key=f"{db}.{source.fragment_table}",
                )
            )
    run = await execute_plan(escaped_query, items, items, per_table_limit)
    return (
        [hit.row for hit in run.hits],
        run.upstream_total_hits,
        len(run.gaps),
        [o.http_status for o in run.gaps],
    )
