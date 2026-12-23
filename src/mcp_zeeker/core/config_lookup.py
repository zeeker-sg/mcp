"""
Config lookup helpers for denylists and per-table config (D2-10).

Provides:
- hidden_columns_for(database, table) — SINGLE call-site that reads
  config.HIDDEN_COLUMNS. No other module in the codebase may read
  HIDDEN_COLUMNS directly (Pitfall 4 prevention).
- url_column_for(database, table)   — SINGLE call-site that reads
  config.URL_COLUMNS. Plan 03-04 (Slice C, FETCH-04) routes the fetch handler
  through this helper so the unsupported_table_for_fetch check has exactly
  one definition (mirror of hidden_columns_for discipline).

- public_surface(database, summary) / public_table(...) — PUB-1's single
  resolver: what is public (declared ∩ upstream-visible), which columns, and
  which operations are open right now. Every tool path consults it.

References: D2-10, D3-14, Pitfall 4, PUB-1.
"""

from __future__ import annotations

from dataclasses import dataclass

from mcp_zeeker import config
from mcp_zeeker.core.catalog import Operation, TableDecl, channel_confined, fts_index_columns
from mcp_zeeker.core.datasette_client import DatabaseSummary, TableSummary


def hidden_columns_for(database: str, table: str) -> set[str]:
    """Return the union of global and per-table hidden columns for database.table.

    config.HIDDEN_COLUMNS shape (Phase 2):
      dict[str, set[str]] keyed on:
      - "*"              — global hidden columns (applied to every table)
      - "<db>.<table>"   — per-table hidden columns

    This is the ONLY call-site for config.HIDDEN_COLUMNS. Never read
    config.HIDDEN_COLUMNS directly from handlers — always use this helper.
    Centralizes the union logic and makes future changes a one-line edit.

    EVID-1: the table's declared `withheld_fields` (disputed text that is not
    public pending review) are part of the answer. They are never in the
    declared public fields, so this adds nothing to what is stripped; it is
    what tells the drift check that these upstream columns are known and
    deliberately withheld rather than undeclared.
    """
    hidden = config.HIDDEN_COLUMNS.get("*", set()) | config.HIDDEN_COLUMNS.get(
        f"{database}.{table}", set()
    )
    decl = config.CATALOG.table(database, table)
    if decl is not None and decl.withheld_fields:
        hidden = hidden | set(decl.withheld_fields)
    return hidden


def hidden_tables_for(database: str) -> set[str]:
    """Return every config-hidden table name for `database`.

    config.HIDDEN_TABLES shape:
      dict[str, set[str]] keyed on:
      - "*"     — withheld from every database (CAT-1 operational tables)
      - "<db>"  — per-database hidden tables

    This is the ONLY call-site for config.HIDDEN_TABLES (enforced by
    tests/test_config_lookup_single_source.py), so the global entries cannot
    be forgotten for a database: discovery, retrieval, search and the FTS
    warmer all see the same union.
    """
    return config.HIDDEN_TABLES.get("*", set()) | config.HIDDEN_TABLES.get(database, set())


def url_column_for(database: str, table: str) -> str | None:
    """Return the URL column name for `database.table`, or None if not URL-keyed.

    config.URL_COLUMNS shape (Phase 2):
      dict[str, str] keyed on "<db>.<table>" (no global default).
      Example: "zeeker-judgements.judgments" -> "source_url".

    This is the ONLY call-site for config.URL_COLUMNS. The fetch handler
    (Plan 03-04, D3-14 step 2) consumes this helper and raises
    unsupported_table_for_fetch when the return value is None. Mirror of
    hidden_columns_for's single-source-of-truth discipline (D2-10).

    No walrus, no defaults beyond None — callers MUST handle the None case
    via raise_unsupported_table_for_fetch (FETCH-04).
    """
    return config.URL_COLUMNS.get(f"{database}.{table}")


def public_fields(database: str, table: str) -> frozenset[str]:
    """Declared fields of `database.table` minus withheld identifiers: the
    most any output for that table (row, preview, citation) may read. Pure
    config — upstream presence narrows this further in `public_surface`.
    Empty for an undeclared table."""
    decl = config.CATALOG.table(database, table)
    if decl is None:
        return frozenset()
    return frozenset(decl.fields) - hidden_columns_for(database, table)


# ---------------------------------------------------------------------------
# PUB-1 — the public surface resolver (declared ∩ upstream-visible)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PublicTable:
    """One table as the public may see it, for one upstream summary.

    `columns` are the declared fields that upstream currently exposes, in
    upstream order, minus withheld identifiers. `operations` are the declared
    operations whose upstream preconditions hold right now (a URL column that
    upstream dropped closes fetch; an index holding an undeclared column closes
    that search channel). `record_index` / `passage_index` are the confined
    FTS index columns (index order) when the matching channel is open.
    """

    database: str
    name: str
    decl: TableDecl
    upstream: TableSummary
    columns: tuple[str, ...]
    operations: frozenset[Operation]
    record_index: tuple[str, ...] | None = None
    passage_index: tuple[str, ...] | None = None

    @property
    def column_set(self) -> frozenset[str]:
        return frozenset(self.columns)

    def permits(self, operation: Operation) -> bool:
        return operation in self.operations


def public_surface(database: str, summary: DatabaseSummary) -> dict[str, PublicTable]:
    """THE resolver: every public table of `database` under `summary`.

    Pure (no I/O, no logging): callers pass the summary they already hold, so
    the resolver never adds an upstream request. Public = declared in
    config.CATALOG with at least one operation ∩ present upstream ∩ not
    upstream-hidden ∩ not config-hidden. Anything else — undeclared,
    withheld, missing or hidden upstream — is absent from the result, so the
    caller's "not in the public surface" branch is the same branch a
    nonexistent name takes.
    """
    if database not in config.ALLOWED_DATABASES:
        return {}
    hidden_tables = hidden_tables_for(database)
    by_name = {t.name: t for t in summary.tables}
    base: dict[str, tuple[TableDecl, TableSummary, tuple[str, ...]]] = {}
    for decl in config.CATALOG.tables_in(database):
        if not decl.operations:
            continue
        up = by_name.get(decl.table)
        if up is None or up.hidden or decl.table in hidden_tables:
            continue
        permitted = set(decl.fields) - hidden_columns_for(database, decl.table)
        cols = tuple(c for c in up.columns if c in permitted)
        base[decl.table] = (decl, up, cols)

    out: dict[str, PublicTable] = {}
    for name, (decl, up, cols) in base.items():
        colset = set(cols)
        ops: set[Operation] = set()
        if decl.structured_query:
            ops.add(Operation.STRUCTURED_QUERY)
        if decl.url_column is not None and decl.url_column in colset:
            ops.add(Operation.URL_FETCH)
        fr = decl.fragment_of
        if fr is not None and fr.parent_table in base:
            p_decl, p_up, p_cols = base[fr.parent_table]
            if (
                p_decl.url_column is not None
                and p_decl.url_column in p_cols
                and fr.parent_fk in up.columns
                and fr.parent_pk in p_up.columns
                and fr.order_by in colset
            ):
                ops.add(Operation.PARENT_JOIN)
        record_index = None
        rs = decl.record_search
        if rs is not None and up.fts_table and up.fts_table != name:
            idx = fts_index_columns(summary.tables, up.fts_table)
            if _record_channel_open(rs, idx, colset):
                ops.add(Operation.SEARCH_RECORD)
                record_index = tuple(idx)
        passage_index = None
        ps = decl.passage_search
        if ps is not None:
            frag = by_name.get(ps.fragment_table)
            if (
                frag is not None
                and not frag.hidden
                and frag.fts_table
                and ps.link in frag.columns
                and ps.key in up.columns
            ):
                f_decl = base.get(ps.fragment_table)
                f_cols = set(f_decl[2]) if f_decl else set()
                idx = fts_index_columns(summary.tables, frag.fts_table)
                if channel_confined(idx, tuple(c for c in ps.fields if c in f_cols)):
                    ops.add(Operation.SEARCH_PASSAGE)
                    passage_index = tuple(idx)
        out[name] = PublicTable(
            database=database,
            name=name,
            decl=decl,
            upstream=up,
            columns=cols,
            operations=frozenset(ops),
            record_index=record_index,
            passage_index=passage_index,
        )
    return out


def _record_channel_open(rs, index_columns: list[str] | None, public_columns: set[str]) -> bool:
    """PUB-1 / EVID-1: may this table's record index be searched right now?

    Unrestricted matching (no `match_fields`): the live index must hold only
    declared search fields that are public columns — the query is matched
    against the whole index, so every indexed column must be approved text.

    Restricted matching (`match_fields` declared): the query is matched
    against the match field alone, so the index may also hold the OTHER
    declared index fields (withheld text is tolerated in the index, never
    matched). The channel opens only if the match field is a public column
    AND is in the live index. Any index column that is not a declared index
    field still blocks the channel, exactly as before.
    """
    if not rs.match_fields:
        return channel_confined(index_columns, tuple(c for c in rs.fields if c in public_columns))
    if not channel_confined(index_columns, rs.fields):
        return False
    return all(c in public_columns and c in index_columns for c in rs.match_fields)


def public_table(database: str, table: str, summary: DatabaseSummary) -> PublicTable | None:
    """The public view of one table, or None (undeclared / withheld / absent)."""
    return public_surface(database, summary).get(table)
