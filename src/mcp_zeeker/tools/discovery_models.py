"""
Phase 1 — draft input models for discovery tools.
Phase 2 — output models for describe_table (TableSchema, ColumnInfo).

Phase 3 (retrieval) / Phase 4 (search) will revise per D-04 caveat.

These models are INTERNAL validators (ANNO-04: extra='forbid').
They are NOT registered as FastMCP tool parameters — tool signatures use
plain Annotated[T, Field(...)] per-parameter style (Pattern E / TRANSPORT-04).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ListDatabasesInput(BaseModel):
    """Input model for list_databases. No parameters (PRD §7.1)."""

    model_config = ConfigDict(extra="forbid")


class ListTablesInput(BaseModel):
    """Input model for list_tables (Phase 2 will register). PRD §7.2."""

    model_config = ConfigDict(extra="forbid")

    database: str


class DescribeTableInput(BaseModel):
    """Input model for describe_table (Phase 2 will register). PRD §7.3."""

    model_config = ConfigDict(extra="forbid")

    database: str
    table: str


# ---------------------------------------------------------------------------
# Phase 2 — describe_table OUTPUT models (DISC-03, D2-12)
# ---------------------------------------------------------------------------


class ColumnInfo(BaseModel):
    """Per-column descriptor in TableSchema (DISC-03, Pattern N).

    extra='forbid' ensures downstream schema drift is caught at construction time.
    Upstream foreign_keys/indexes/triggers are NEVER read into this model — only
    the flat columns list flows through (T-02-schema-leak threat mitigation).
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    type: str  # SQLite affinity type: TEXT, INTEGER, REAL, BLOB, NUMERIC
    description: str = ""


class TableSchema(BaseModel):
    """Locked 8-field output schema for describe_table responses (D2-12, DISC-03).

    Field declaration ORDER is load-bearing per D2-12 — model_dump() preserves it
    so Envelope.for_rows(rows=[schema.model_dump()]) produces a deterministic response.

    extra='forbid' blocks any attempt to pass foreign_keys, indexes, or triggers from
    upstream Datasette payloads into the response (T-02-schema-leak mitigation).
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    columns: list[ColumnInfo]
    light_columns: list[str]
    available_columns: list[str]
    url_keyed: bool
    supports_fragments: bool
    row_count: int | None
    description: str = ""


# ---------------------------------------------------------------------------
# CAT-2 — list_databases(view="collections") row (declared, availability unchecked)
# ---------------------------------------------------------------------------


class CollectionRow(BaseModel):
    """One row of the collection directory. Field order is the wire key order.

    Every value is DECLARED by the reviewed catalog: `availability` is always
    "unchecked" and `basis` always "declared". `evidence_date` dates the review
    (the schema snapshot the declaration was checked against), not the data;
    `source_freshness` stays "unknown" until a reviewed source supplies it.
    `index_license*` describes the index/metadata only and never grants rights
    over source text — see `text_policy` and `limitations`.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str
    label: str
    purpose: str
    source_type: str
    database: str
    tables: list[str]
    # tool -> "all" (every table in the collection) or the tables that offer it
    operations: dict[str, str | list[str]]
    search_channels: list[str]  # usable channels: "record", "passage" (ranking-mode aware)
    in_default_search: bool
    limitations: list[str]
    attribution: str
    index_license: str
    index_license_url: str | None
    index_license_status: str  # "configured" | "conflicting"
    text_policy: str
    # Named lookup_hints, not lookup: evidence rows from search carry a
    # `lookup` object of a different shape (EVID-1).
    lookup_hints: dict[str, str]  # tool -> approved direct-lookup use
    aliases: list[str]
    catalog_revision: str
    availability: str
    basis: str
    evidence_date: str
    source_freshness: str
    citation: str = Field(alias="_citation", min_length=1)
