"""
Collection directory (CAT-2) — `list_databases(view="collections")`.

Pure and catalog-only: rows are built from reviewed declarations
(`config.CATALOG`), with NO Datasette request, no summary cache and no metadata
cache. Nothing here imports a client. A row says what the catalog DECLARES; it
makes no claim about live availability (`availability="unchecked"`,
`basis="declared"`) or source freshness (`source_freshness="unknown"`). The
one installation fact applied is local configuration: the search channels the
configured ranking mode enables (`config.passage_search_enabled`).

Errors are fixed literals through the sole-emission helpers below; the caller's
`q`, `view` and cursor are never echoed (INJ-05).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import NoReturn

from fastmcp.exceptions import ToolError
from pydantic import ValidationError

from mcp_zeeker import config
from mcp_zeeker.core.catalog import (
    Catalog,
    CollectionDecl,
    LicenseStatus,
    Operation,
    ReviewStatus,
    TableDecl,
)
from mcp_zeeker.core.cursor import (
    canonical_directory_shape,
    decode_directory_cursor,
    encode_directory_cursor,
)
from mcp_zeeker.tools.discovery_models import CollectionRow

VIEW_DATABASES = "databases"
VIEW_COLLECTIONS = "collections"
DEFAULT_LIMIT = 10
MAX_LIMIT = 20
Q_MAX_CHARS = 100

AVAILABILITY = "unchecked"
BASIS = "declared"
FRESHNESS_UNKNOWN = "unknown"

# Tool names a collection can offer, in presentation order.
_TOOL_OPERATIONS: tuple[tuple[str, tuple[Operation, ...]], ...] = (
    ("search", (Operation.SEARCH_RECORD, Operation.SEARCH_PASSAGE)),
    ("query_table", (Operation.STRUCTURED_QUERY,)),
    ("fetch", (Operation.URL_FETCH,)),
)


# ---------------------------------------------------------------------------
# Sole emission points for directory option errors (fixed literals)
# ---------------------------------------------------------------------------


def raise_unsupported_view() -> NoReturn:
    raise ToolError("invalid_query: view must be 'databases' or 'collections'")


def raise_collection_only_option() -> NoReturn:
    raise ToolError(
        "invalid_query: q, limit and cursor apply only to view='collections', "
        "not to the live databases view"
    )


def raise_invalid_filter() -> NoReturn:
    raise ToolError("invalid_query: q must be 1 to 100 characters after trimming")


def raise_invalid_limit() -> NoReturn:
    raise ToolError("invalid_query: limit must be an integer from 1 to 20")


# ---------------------------------------------------------------------------
# Request validation
# ---------------------------------------------------------------------------


class _Rejected:
    """Stands in for an argument of the wrong type (see `tolerant`)."""

    def __repr__(self) -> str:  # never carries the offending value
        return "<rejected>"


REJECTED = _Rejected()


def tolerant(value: object, handler) -> object:
    """Pydantic wrap validator: valid input passes through unchanged; input of
    the wrong type becomes `REJECTED` instead of a framework validation error.

    The framework's own message quotes the offending value. Replacing it lets
    `check_options` reject with a FIXED `invalid_query` literal (INJ-05). The
    JSON schema is unaffected (wrap validators are invisible to it).
    """
    try:
        return handler(value)
    except ValidationError:
        return REJECTED


def tolerant_int(value: object, handler) -> object:
    """`tolerant` for an integer option, rejecting Booleans BEFORE lax integer
    coercion would turn `true` into 1 (JSON has no int/bool overlap; Python's
    bool is an int subclass). Other coercions the framework accepts today
    ("5", 1.0) are unchanged. Schema-invisible like `tolerant`."""
    if isinstance(value, bool):
        return REJECTED
    return tolerant(value, handler)


@dataclass(frozen=True)
class DirectoryRequest:
    q: str | None  # normalised: trimmed + casefolded; None = unfiltered
    limit: int
    cursor: str | None


def check_options(
    view: object, q: object, limit: object, cursor: object
) -> DirectoryRequest | None:
    """Validate the four list_databases options.

    Returns None for the live inventory (`view="databases"`) and a normalised
    request for the directory. `q`, `limit` and `cursor` count as supplied when
    they are not None (their defaults are None; the directory applies its own
    default limit), so passing `limit=10` on the live view is rejected.
    """
    if not isinstance(view, str) or view not in (VIEW_DATABASES, VIEW_COLLECTIONS):
        raise_unsupported_view()
    if view == VIEW_DATABASES:
        if q is not None or limit is not None or cursor is not None:
            raise_collection_only_option()
        return None
    normalised: str | None = None
    if q is not None:
        if not isinstance(q, str):
            raise_invalid_filter()
        trimmed = q.strip()
        if not 1 <= len(trimmed) <= Q_MAX_CHARS:
            raise_invalid_filter()
        normalised = trimmed.casefold()
    if limit is None:
        limit = DEFAULT_LIMIT
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise_invalid_limit()
    if cursor is not None and not isinstance(cursor, str):
        # Direct callers only: the framework already types the argument.
        raise ToolError("invalid_cursor: cursor is malformed")
    return DirectoryRequest(q=normalised, limit=limit, cursor=cursor)


# ---------------------------------------------------------------------------
# Matching, paging
# ---------------------------------------------------------------------------


def _matches(decl: CollectionDecl, q: str) -> bool:
    """Case-insensitive LITERAL substring over id, label and aliases only."""
    haystacks = (decl.id, decl.label, *decl.aliases)
    return any(q in h.casefold() for h in haystacks)


@dataclass(frozen=True)
class DirectoryPage:
    rows: list[dict]
    next_cursor: str | None
    total: int


def build_page(
    catalog: Catalog,
    request: DirectoryRequest,
    *,
    evidence_date: str,
    retrieved_at: datetime,
) -> DirectoryPage:
    shape = canonical_directory_shape(catalog.revision, VIEW_COLLECTIONS, request.q, request.limit)
    after = decode_directory_cursor(request.cursor, shape) if request.cursor is not None else None
    matched = sorted(
        (
            c
            for c in catalog.collections
            if _public_tables(catalog, c) and (request.q is None or _matches(c, request.q))
        ),
        key=lambda c: c.id,
    )
    remaining = [c for c in matched if after is None or c.id > after]
    window = remaining[: request.limit]
    next_cursor = (
        encode_directory_cursor(shape, window[-1].id) if len(remaining) > len(window) else None
    )
    rows = [
        collection_row(catalog, c, evidence_date=evidence_date, retrieved_at=retrieved_at)
        for c in window
    ]
    return DirectoryPage(rows=rows, next_cursor=next_cursor, total=len(matched))


# ---------------------------------------------------------------------------
# Row construction (declared facts only)
# ---------------------------------------------------------------------------


def _public_tables(catalog: Catalog, decl: CollectionDecl) -> list[TableDecl]:
    found = (catalog.public_decl(decl.database, name) for name in decl.tables)
    return [t for t in found if t is not None]


def _operations(tables: list[TableDecl]) -> dict[str, str | list[str]]:
    """Tool -> "all" (every table of the collection) or the tables that offer it."""
    out: dict[str, str | list[str]] = {}
    for tool, ops in _TOOL_OPERATIONS:
        offering = [t.table for t in tables if t.operations & set(ops)]
        if offering:
            out[tool] = "all" if len(offering) == len(tables) else offering
    return out


def _declared_channels(tables: list[TableDecl]) -> list[str]:
    channels = []
    if any(Operation.SEARCH_RECORD in t.operations for t in tables):
        channels.append("record")
    if any(Operation.SEARCH_PASSAGE in t.operations for t in tables):
        channels.append("passage")
    return channels


def _enabled_channels(declared: list[str]) -> list[str]:
    """Declared channels ∩ what the configured ranking mode can dispatch
    (the planner's rule: no passage search in "legacy" mode)."""
    if config.passage_search_enabled():
        return list(declared)
    return [c for c in declared if c != "passage"]


def _limitations(
    decl: CollectionDecl,
    operations: dict,
    declared: list[str],
    channels: list[str],
    license_status: LicenseStatus,
) -> list[str]:
    """Declared limitations, plus facts derived from the declarations that a
    reader must not have to infer (record-only search, pending review)."""
    out = list(decl.limitations)
    lowered = " ".join(out).lower()
    if "search" not in operations:
        if "search" not in lowered:
            out.append("Not searchable.")
    elif "passage" in declared and "passage" not in channels:
        out.append("Record search only here: passage search needs a ranked search mode.")
    elif channels == ["record"] and "passage" not in lowered:
        out.append("Record search only (no passage search).")
    if decl.review.status is not ReviewStatus.GRANDFATHERED:
        out.append(f"Review {decl.review.status.value}: served in a restricted position.")
    if license_status is not LicenseStatus.CONFIGURED and "licen" not in lowered:
        out.append("License metadata conflicts; reuse terms unconfirmed.")
    return out


def _lookup(decl: CollectionDecl) -> dict[str, str]:
    """Direct-lookup hints: tool -> approved use."""
    out: dict[str, str] = {}
    for lk in decl.lookups:
        out[lk.tool] = f"{out[lk.tool]} {lk.note}" if lk.tool in out else lk.note
    return out


def collection_row(
    catalog: Catalog,
    decl: CollectionDecl,
    *,
    evidence_date: str,
    retrieved_at: datetime,
) -> dict:
    tables = _public_tables(catalog, decl)
    operations = _operations(tables)
    declared_channels = _declared_channels(tables)
    channels = _enabled_channels(declared_channels)
    db = catalog.database(decl.database)
    license_status = db.license_status if db is not None else LicenseStatus.CONFIGURED

    licenses = {lic for t in tables if (lic := catalog.license_for(decl.database, t.table))}
    if len(licenses) == 1:
        ((license_name, license_url),) = licenses
    else:
        license_name, license_url = ("mixed" if licenses else ""), None

    if license_status is not LicenseStatus.CONFIGURED:
        # Conflicting licence metadata: show the non-granting licence that
        # evidence rows are served with (the tables' reviewed content policy),
        # never the configured index licence, so the directory and the rows
        # cannot contradict each other (EVID-1).
        served = {
            (t.content_policy.license, t.content_policy.license_url or None)
            for t in tables
            if t.content_policy is not None
        }
        if len(served) == 1:
            ((license_name, license_url),) = served

    policies = {t.text_policy for t in tables}
    text_policy = next(iter(policies)) if len(policies) == 1 else "mixed"
    if license_status is not LicenseStatus.CONFIGURED and text_policy in ("allowed", "mixed"):
        text_policy = "unconfirmed"  # an index license is never a grant over source text

    attributions: list[str] = []
    for t in tables:
        if t.attribution not in attributions:
            attributions.append(t.attribution)

    row = CollectionRow(
        id=decl.id,
        label=decl.label,
        purpose=decl.purpose,
        source_type=decl.source_type.value,
        database=decl.database,
        tables=[t.table for t in tables],
        operations=operations,
        search_channels=channels,
        in_default_search=decl.default_search,
        limitations=_limitations(decl, operations, declared_channels, channels, license_status),
        attribution="; ".join(attributions),
        index_license=license_name,
        index_license_url=license_url,
        index_license_status=license_status.value,
        text_policy=text_policy,
        lookup_hints=_lookup(decl),
        aliases=list(decl.aliases),
        catalog_revision=catalog.revision,
        availability=AVAILABILITY,
        basis=BASIS,
        evidence_date=evidence_date,
        source_freshness=FRESHNESS_UNKNOWN,
        citation=(
            f"Zeeker collection directory: {decl.id} (revision {catalog.revision}), "
            f"retrieved {retrieved_at.replace(microsecond=0).isoformat()}"
        ),
    )
    return row.model_dump(by_alias=True)
