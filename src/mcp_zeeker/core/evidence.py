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
                        and fetch is open right now. Such a lookup also
                        carries `if_ambiguous`: {"tool": "query_table",
                        "arguments": {database, table, filters: [locator
                        exact url, + the hit's own date column exact, only
                        when the date is a strict ISO-8601 date or
                        date-time]}} (R03) — the route to use when the URL
                        turns out to be shared (fetch then fails rather than
                        return another record). It may return several
                        records, all at that URL and including this one; the
                        caller compares their title and date (data) with
                        the hit. It never carries the title or other text;
                      {"tool": "query_table", "arguments": {database, table,
                        filters: [{column: <locator>, op: "exact", value}]}}
                        otherwise — it returns every row sharing that source
                        locator, never an arbitrary first one;
                      {"publisher_url": url} when no public tool can.

Everything is derived from the catalog declaration of the row's table and
the plan target that produced it, plus the resolver's view of the table in
the search's own discovery snapshot. No upstream request, no upstream text:
the only value copied from the row is its own `url` (its citation locator),
and, inside `if_ambiguous`, its own `date` when that is a strict ISO-8601
calendar date or date-time (checked by shape and by parsing).
Legacy responses never call this module.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from mcp_zeeker import config
from mcp_zeeker.core.catalog import Operation
from mcp_zeeker.core.config_lookup import PublicTable
from mcp_zeeker.core.search import resolve_preview_columns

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
    # R03: the public date column that narrows a shared URL (None: locator
    # only); `if_ambiguous` is offered only on a FETCH route whose table
    # permits query_table on the locator.
    disambiguate: bool = False
    date_column: str | None = None

    def lookup(self, url: object, row: dict | None = None) -> dict:
        if not isinstance(url, str) or not url:
            # Unreachable for an emitted row (a row without its locator
            # fails its target), kept total for safety.
            return {"publisher_url": None}
        if self.route is LookupRoute.FETCH:
            out: dict = {
                "tool": "fetch",
                "arguments": {"database": self.database, "table": self.table, "url": url},
            }
            if self.disambiguate:
                filters = [{"column": self.locator, "op": "exact", "value": url}]
                date = (row or {}).get("date")
                if self.date_column is not None and _iso_date(date):
                    filters.append({"column": self.date_column, "op": "exact", "value": date})
                out["if_ambiguous"] = {
                    "tool": "query_table",
                    "arguments": {
                        "database": self.database,
                        "table": self.table,
                        "filters": filters,
                    },
                }
            return out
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
    disambiguate = False
    date_column = None
    if (
        route is LookupRoute.FETCH
        and public is not None
        and locator in public.column_set
        and public.permits(Operation.STRUCTURED_QUERY)
    ):
        # The hit's own date, through the same reviewed preview mapping
        # search used to fill it (public column only). Never the title: a
        # lookup is executed by callers, so it carries no free upstream text.
        disambiguate = True
        preview = resolve_preview_columns(database, table, set(public.column_set)) or {}
        column = preview.get("date")
        if column is not None and column in public.column_set and column != locator:
            date_column = column
    return TableLabels(
        database=database,
        table=table,
        source_type=decl.source_type.value,
        summary_origin=decl.summary_origin.value,
        text_policy=decl.text_policy,
        route=route,
        locator=locator,
        disambiguate=disambiguate,
        date_column=date_column,
    )


_ISO_DATE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(?:T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-][0-9]{2}:[0-9]{2})?)?",
    re.ASCII,
)


def _iso_date(value: object) -> bool:
    """True only for a strict ISO-8601 calendar date (`YYYY-MM-DD`) or
    date-time (`YYYY-MM-DDThh:mm[:ss[.ffffff]][Z|±hh:mm]`) that also parses.
    Anything else — free text, a number, an impossible date — is not copied
    into a lookup (R03)."""
    if not isinstance(value, str) or _ISO_DATE.fullmatch(value) is None:
        return False
    try:
        if "T" in value:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        else:
            date.fromisoformat(value)
    except ValueError:
        return False
    return True


def labelled_row(row: dict, collection: str, labels: TableLabels) -> dict:
    """`row` plus the five evidence labels (a new dict; `row` is untouched)."""
    return {
        **row,
        "collection": collection,
        "source_type": labels.source_type,
        "summary_origin": labels.summary_origin,
        "text_policy": labels.text_policy,
        "lookup": labels.lookup(row.get("url"), row),
    }
