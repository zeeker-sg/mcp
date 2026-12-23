"""
Search plan (SRCH-1) — what one `search` call intends to ask, frozen from the
DECLARED catalog and the request before any upstream metadata is read.

Pure: no I/O, no logging, no `config` import. The caller passes the catalog
and the few knobs the plan depends on, so the builder can be unit-tested with
any catalog (including a synthetic 10x one).

A plan is an ordered tuple of targets. Each target is exactly one
(collection, public table, channel) tuple and appears once:

- `record`  — the table's own full-text index.
- `passage` — the table's passage index. The target names the PUBLIC PARENT
  table; the fragment table and its index are internal and never part of a
  plan.

All three ways of choosing a scope produce the same plan type, so there is one
dispatch path:

- default      (no selector)      → the collections declared `default_search`
- `databases`  (legacy selector)  → the searchable collections of those databases
- `collections`                   → exactly those collections

A table is searched only through a collection. A table that upstream indexes
but no collection lists is never planned (a new feed cannot join a search
through index discovery).

Order: databases alphabetically (the legacy dispatch order), then collections
in catalog order, then tables in collection order, `record` before `passage`.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum

from mcp_zeeker.core.catalog import Catalog, CollectionDecl, TableDecl


class Channel(StrEnum):
    """How a table is searched."""

    RECORD = "record"
    PASSAGE = "passage"


class Selector(StrEnum):
    """Which argument chose the scope."""

    DEFAULT = "default"
    DATABASES = "databases"
    COLLECTIONS = "collections"


class ScopeProblem(StrEnum):
    """Why a requested scope is rejected before dispatch (closed set). Each
    maps to one fixed `invalid_query` literal in `core/visibility.py`."""

    COLLECTION_COUNT = "collection_count"
    BOTH_SELECTORS = "both_selectors"
    UNKNOWN_COLLECTION = "unknown_collection"
    QUERY_ONLY_COLLECTION = "query_only_collection"
    TOO_BROAD = "too_broad"


class ScopeRejected(Exception):
    """The requested scope is invalid. Carries the problem only — never the
    caller's collection ID, database or query."""

    def __init__(self, problem: ScopeProblem) -> None:
        super().__init__(problem.value)
        self.problem = problem


class UnknownDatabase(Exception):
    """A `databases` entry is not an allowed database (legacy `unknown_database`)."""

    def __init__(self, database: str) -> None:
        super().__init__("unknown database")
        self.database = database


@dataclass(frozen=True)
class PlanTarget:
    """One planned search: a collection's public table on one channel."""

    collection: str
    database: str
    table: str
    channel: Channel

    @property
    def key(self) -> str:
        """`<db>.<table>` — the public name of the table searched."""
        return f"{self.database}.{self.table}"


@dataclass(frozen=True)
class SearchPlan:
    """The frozen plan of one search call."""

    revision: str
    selector: Selector
    collections: tuple[str, ...]  # resolved IDs, catalog order, no duplicates
    channels: tuple[Channel, ...]  # search modes configured for this call
    targets: tuple[PlanTarget, ...]

    @property
    def databases(self) -> tuple[str, ...]:
        """Databases the plan touches, alphabetically. Nothing else is contacted."""
        return tuple(sorted({t.database for t in self.targets}))

    def targets_in(self, database: str) -> tuple[PlanTarget, ...]:
        return tuple(t for t in self.targets if t.database == database)


# The size of the largest `collections` list the tool accepts (SRCH-1: "1-9
# IDs before deduplication").
MAX_COLLECTION_IDS = 9


def _record_searchable(decl: TableDecl | None, denylist: Sequence[str]) -> bool:
    return (
        decl is not None
        and bool(decl.operations)
        and decl.record_search is not None
        # D4-04 defence in depth: a fragment table is never a record target,
        # even if one were declared searchable by mistake.
        and not any(decl.table.endswith(suffix) for suffix in denylist)
    )


def _passage_searchable(decl: TableDecl | None) -> bool:
    return decl is not None and bool(decl.operations) and decl.passage_search is not None


def collection_targets(
    catalog: Catalog,
    collection: CollectionDecl,
    *,
    passages: bool,
    denylist: Sequence[str] = (),
) -> tuple[PlanTarget, ...]:
    """The declared targets of one collection, in table order."""
    out: list[PlanTarget] = []
    for table in collection.tables:
        decl = catalog.table(collection.database, table)
        if _record_searchable(decl, denylist):
            out.append(PlanTarget(collection.id, collection.database, table, Channel.RECORD))
        if passages and _passage_searchable(decl):
            out.append(PlanTarget(collection.id, collection.database, table, Channel.PASSAGE))
    return tuple(out)


def is_searchable(
    catalog: Catalog, collection: CollectionDecl, *, denylist: Sequence[str] = ()
) -> bool:
    """True when the collection declares any search channel at all. A
    collection that is structured-query only (e.g. `citing-cases`) is not."""
    return bool(collection_targets(catalog, collection, passages=True, denylist=denylist))


def searchable_collection_ids(catalog: Catalog, *, denylist: Sequence[str] = ()) -> tuple[str, ...]:
    return tuple(c.id for c in catalog.collections if is_searchable(catalog, c, denylist=denylist))


def query_only_collection_ids(catalog: Catalog, *, denylist: Sequence[str] = ()) -> tuple[str, ...]:
    return tuple(
        c.id for c in catalog.collections if not is_searchable(catalog, c, denylist=denylist)
    )


def build_search_plan(
    catalog: Catalog,
    *,
    databases: Iterable[str] | None,
    collections: Sequence[str] | None,
    allowed_databases: Sequence[str],
    passages: bool,
    max_targets: int,
    denylist: Sequence[str] = (),
) -> SearchPlan:
    """Build the plan for one request, or reject the scope.

    Validation order (part of the contract; every rejection happens here,
    before any upstream call):

      1. `collections` given with 0 or more than 9 IDs  → COLLECTION_COUNT
      2. `collections` given together with a non-null `databases`, even an
         empty one                                      → BOTH_SELECTORS
         (PRD SRCH-1: an empty `databases` means the default scope only
         when `collections` is absent or null)
      3. an ID that is not a collection                 → UNKNOWN_COLLECTION
      4. a collection with no search channel            → QUERY_ONLY_COLLECTION
      5. a `databases` entry that is not allowed        → UnknownDatabase
         (in request order, as before)
      6. more than `max_targets` table/channel pairs    → TOO_BROAD

    `passages` says whether the passage channel is configured for this call
    (it is not in the legacy ranking mode).
    """
    channels = (Channel.RECORD, Channel.PASSAGE) if passages else (Channel.RECORD,)
    requested_dbs = list(databases) if databases else []

    if collections is not None:
        if not 1 <= len(collections) <= MAX_COLLECTION_IDS:
            raise ScopeRejected(ScopeProblem.COLLECTION_COUNT)
        if databases is not None:
            raise ScopeRejected(ScopeProblem.BOTH_SELECTORS)
        wanted = set(collections)
        known = {c.id for c in catalog.collections}
        if not wanted <= known:
            raise ScopeRejected(ScopeProblem.UNKNOWN_COLLECTION)
        chosen = [c for c in catalog.collections if c.id in wanted]
        if any(not is_searchable(catalog, c, denylist=denylist) for c in chosen):
            raise ScopeRejected(ScopeProblem.QUERY_ONLY_COLLECTION)
        selector = Selector.COLLECTIONS
    elif requested_dbs:
        for db in requested_dbs:
            if db not in allowed_databases:
                raise UnknownDatabase(db)
        in_scope = set(requested_dbs)
        chosen = [
            c
            for c in catalog.collections
            if c.database in in_scope and is_searchable(catalog, c, denylist=denylist)
        ]
        selector = Selector.DATABASES
    else:
        chosen = [
            c
            for c in catalog.collections
            if c.default_search and is_searchable(catalog, c, denylist=denylist)
        ]
        selector = Selector.DEFAULT

    targets: list[PlanTarget] = []
    for db in sorted({c.database for c in chosen}):
        for c in chosen:
            if c.database == db:
                targets.extend(collection_targets(catalog, c, passages=passages, denylist=denylist))
    if len(targets) > max_targets:
        raise ScopeRejected(ScopeProblem.TOO_BROAD)
    assert len(set(targets)) == len(targets), "a plan target appears twice"
    return SearchPlan(
        revision=catalog.revision,
        selector=selector,
        collections=tuple(c.id for c in chosen),
        channels=channels,
        targets=tuple(targets),
    )


__all__ = [
    "MAX_COLLECTION_IDS",
    "Channel",
    "PlanTarget",
    "ScopeProblem",
    "ScopeRejected",
    "SearchPlan",
    "Selector",
    "UnknownDatabase",
    "build_search_plan",
    "collection_targets",
    "is_searchable",
    "query_only_collection_ids",
    "searchable_collection_ids",
]
