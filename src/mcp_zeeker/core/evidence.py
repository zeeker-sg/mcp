"""
Row-level evidence labels for coverage-enabled search rows (EVID-1).

A search row that carries `pagination.coverage` (a collection search, or
`include_coverage=true`) also says what kind of evidence it is and how to
retrieve or verify it:

    collection      the public collection the row was searched through
    source_type     the table's declared kind of evidence (court_decision,
                    case_summary, regulatory_guidance, ...)
    summary_origin  who wrote the row's summary text (publisher, zeeker_ai,
                    model_extraction, none, or `unknown` — never guessed)
    text_policy     what the body text may be used for (allowed /
                    process-only / unreviewed) — distinct from the row's
                    `license`, which is the metadata (index) licence
    lookup          how to retrieve this record with a public tool:
                      {"tool": "fetch", "arguments": {database, table, url}}
                        only where the table's URL is a reviewed unique key
                        and fetch is open right now;
                      {"tool": "query_table", "arguments": {database, table,
                        filters: [{column: <locator>, op: "exact", value}]}}
                        otherwise — it returns every row sharing that source
                        locator, never an arbitrary first one;
                      {"publisher_url": url} when no public tool can.

Everything is derived from the catalog declaration of the row's table and
the plan target that produced it, plus the resolver's view of the table in
the search's own discovery snapshot. No upstream request, no upstream text:
the only value copied from the row is its own `url` (its citation locator).
Legacy responses never call this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from mcp_zeeker import config
from mcp_zeeker.core.catalog import Operation
from mcp_zeeker.core.config_lookup import PublicTable

# The keys a coverage-enabled search row gains, in emission order.
LABEL_KEYS: tuple[str, ...] = (
    "collection",
    "source_type",
    "summary_origin",
    "text_policy",
    "lookup",
)


class LookupRoute(StrEnum):
    FETCH = "fetch"
    QUERY_TABLE = "query_table"
    PUBLISHER = "publisher"


@dataclass(frozen=True)
class TableLabels:
    """The per-table part of the labels, computed once per response."""

    database: str
    table: str
    source_type: str
    summary_origin: str
    text_policy: str
    route: LookupRoute
    locator: str | None

    def lookup(self, url: object) -> dict:
        if not isinstance(url, str) or not url:
            # Unreachable for an emitted row (a row without its locator
            # fails its target), kept total for safety.
            return {"publisher_url": None}
        if self.route is LookupRoute.FETCH:
            return {
                "tool": "fetch",
                "arguments": {"database": self.database, "table": self.table, "url": url},
            }
        if self.route is LookupRoute.QUERY_TABLE:
            return {
                "tool": "query_table",
                "arguments": {
                    "database": self.database,
                    "table": self.table,
                    "filters": [{"column": self.locator, "op": "exact", "value": url}],
                },
            }
        return {"publisher_url": url}


def table_labels(database: str, table: str, public: PublicTable | None) -> TableLabels:
    """Labels of `database.table` from its declaration and its resolved
    public view (`None` when the table is not public in this snapshot)."""
    decl = config.CATALOG.table(database, table)
    assert decl is not None, "a search row always comes from a declared table"
    locator = config.CITATION_LOCATOR_COLUMNS.get((database, table))
    if (
        public is not None
        and decl.unique_url
        and decl.url_column == locator
        and public.permits(Operation.URL_FETCH)
    ):
        route = LookupRoute.FETCH
    elif (
        public is not None
        and locator is not None
        and locator in public.column_set
        and public.permits(Operation.STRUCTURED_QUERY)
    ):
        route = LookupRoute.QUERY_TABLE
    else:
        route = LookupRoute.PUBLISHER
    return TableLabels(
        database=database,
        table=table,
        source_type=decl.source_type.value,
        summary_origin=decl.summary_origin.value,
        text_policy=decl.text_policy,
        route=route,
        locator=locator,
    )


def labelled_row(row: dict, collection: str, labels: TableLabels) -> dict:
    """`row` plus the five evidence labels (a new dict; `row` is untouched)."""
    return {
        **row,
        "collection": collection,
        "source_type": labels.source_type,
        "summary_origin": labels.summary_origin,
        "text_policy": labels.text_policy,
        "lookup": labels.lookup(row.get("url")),
    }
