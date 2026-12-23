"""
Typed publication catalog (PUB-1 / CAT-1) — types and pure functions only.

This module defines the SHAPE of a reviewed publication decision. The
decisions themselves (which tables, fields, operations, licenses, collections)
are declared in `mcp_zeeker.config` ("rooted in config.py"), which imports
this module — so this module must never import `config` (or anything that
does). Everything here is pure: no I/O, no logging, no upstream calls.

Vocabulary
----------
- **TableDecl** — one reviewed table: its permitted fields, explicit light
  projection, description, citation recipe, text policy and the operations it
  supports. Each operation is declared independently:
    * structured query (`structured_query=True`)            → query_table / describe_table
    * search on records (`record_search=RecordSearch(...)`) → search, record channel
    * search on passages (`passage_search=PassageSearch(...)`, on the PARENT)
    * URL fetch (`url_column=...`)                          → fetch
    * parent join (`fragment_of=FragmentRoute(...)`, on the FRAGMENT table)
- **WithheldTable** — an observed upstream table that is deliberately NOT
  public, with a reason (operational tables, withdrawn routes, routes pending
  review). Withheld tables follow the same public error path as nonexistent
  ones.
- **CollectionDecl** — a user-facing grouping of tables in ONE database
  (CAT-1's nine public IDs). Served by later PRs (directory view, collection
  search scope, coverage); declared here so every surface reads one source.
- **DatabaseDecl** — per-database facts (description, search blurb, index
  license and its status).
- **Catalog** — the bundle, with a `revision` and a content `fingerprint()`.

Runtime rule (implemented in `core.visibility` on top of these types): the
public surface is `declared ∩ upstream-visible`. A table or column that is not
declared is indistinguishable from one that does not exist. A search channel
whose upstream index contains a column outside the channel's declared fields is
blocked.

Review status
-------------
Nobody has recorded a data-steward approval yet, so no declaration names a
reviewer (`Review.reviewer is None` means unassigned — never invent one).
`GRANDFATHERED` marks what was already public at commit 3171d2f and stays
public; `PENDING` marks what was opened after 3171d2f and is served only in its
documented safe position; `WITHDRAWN` marks what is no longer served.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import string
from dataclasses import dataclass, field
from enum import StrEnum

# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class Operation(StrEnum):
    """Public operations, each declared independently (PUB-1)."""

    STRUCTURED_QUERY = "structured_query"
    SEARCH_RECORD = "search_record"
    SEARCH_PASSAGE = "search_passage"
    URL_FETCH = "url_fetch"
    PARENT_JOIN = "parent_join"


class SourceType(StrEnum):
    """What kind of legal evidence a table holds (closed set)."""

    COURT_DECISION = "court_decision"
    MODEL_EXTRACTION = "model_extraction"
    CASE_SUMMARY = "case_summary"
    CASE_METADATA = "case_metadata"
    COMMENTARY = "commentary"
    REFERENCE_MATERIAL = "reference_material"
    PRESS_REPORT = "press_report"
    ENFORCEMENT_DECISION = "enforcement_decision"
    REGULATORY_GUIDANCE = "regulatory_guidance"
    GOVERNMENT_ANNOUNCEMENT = "government_announcement"
    PARLIAMENTARY_RECORD = "parliamentary_record"


# EVID-1 / SRCH-1: kinds of evidence that ARE the source (a court's, a
# regulator's, an agency's or Parliament's own record), as opposed to text
# written about a source (summaries, extractions, metadata, commentary, press
# and reference material). On an exact rank tie at one URL the primary record
# is listed first; nothing else depends on this split.
PRIMARY_SOURCE_TYPES: frozenset[SourceType] = frozenset(
    {
        SourceType.COURT_DECISION,
        SourceType.ENFORCEMENT_DECISION,
        SourceType.REGULATORY_GUIDANCE,
        SourceType.GOVERNMENT_ANNOUNCEMENT,
        SourceType.PARLIAMENTARY_RECORD,
    }
)


class SummaryOrigin(StrEnum):
    """Who wrote the text a row offers as its summary. Never guessed:
    `UNKNOWN` is the honest default; `NONE` means the table has no summary
    text (the preview `summary` slot is empty or carries a label)."""

    PUBLISHER = "publisher"
    ZEEKER_AI = "zeeker_ai"
    MODEL_EXTRACTION = "model_extraction"
    NONE = "none"
    UNKNOWN = "unknown"


class ReviewStatus(StrEnum):
    GRANDFATHERED = "grandfathered"  # public at 3171d2f; stays public
    PENDING = "pending"  # opened after 3171d2f; served only in its safe position
    WITHDRAWN = "withdrawn"  # not served


class LicenseStatus(StrEnum):
    CONFIGURED = "configured"  # config value; no known conflict; not steward-reviewed
    CONFLICTING = "conflicting"  # upstream metadata and config disagree


# ---------------------------------------------------------------------------
# Declarations
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Review:
    """Review record. `reviewer=None` means unassigned (no recorded approval)."""

    status: ReviewStatus
    note: str = ""
    reviewer: str | None = None


GRANDFATHERED = Review(ReviewStatus.GRANDFATHERED, "public at 3171d2f")


@dataclass(frozen=True)
class DateSemantics:
    """Which column dates a row, and what that date means."""

    column: str
    meaning: str


@dataclass(frozen=True)
class Citation:
    """Citation recipe: `{name}` placeholders over permitted fields.

    `locator` (EVID-1) is the column a row must carry to be citable; a row
    without it fails explicitly. `optional_segments` maps a field to the exact
    template segment dropped when that field is blank.
    """

    template: str
    locator: str | None = None
    optional_segments: dict[str, str] = field(default_factory=dict)

    def placeholders(self) -> set[str]:
        names = {fn for _, fn, _, _ in string.Formatter().parse(self.template) if fn}
        names.discard("retrieved_at")
        return names


@dataclass(frozen=True)
class ContentPolicy:
    """Text policy for heavy (body) fields, emitted as `retrieved_content._policy`."""

    source: str
    license: str
    license_url: str
    redistribution: str  # "allowed" | "process-only"

    def as_dict(self) -> dict[str, str | None]:
        # An empty licence URL is served as null, as on rows and provenance
        # (COMPAT-1: the representation 3171d2f clients already accept).
        return {
            "source": self.source,
            "license": self.license,
            "license_url": self.license_url or None,
            "redistribution": self.redistribution,
        }


@dataclass(frozen=True)
class RecordSearch:
    """Search on records (one FTS index over the table itself).

    `fields` are the columns the upstream index may contain. If the live index
    holds ANY other column the channel is blocked (PUB-1: confine indexed
    text). `preview` overrides the default preview-column resolution
    (`None` suppresses a preview field). `snippet=False` keeps
    `match_context` null and stops the extract being computed upstream.

    `match_fields` (EVID-1) restricts MATCHING to a reviewed subset of the
    index: empty (the default) matches on every index field; when set, the
    query is only ever matched against these columns, and the other declared
    index fields are tolerated in the index but never matched, returned or
    snippeted. It is how a table whose index holds a withheld field
    (`TableDecl.withheld_fields`) keeps a search channel: an index field that
    is withheld MUST be excluded here by declaration, and an index field that
    is in neither list still blocks the channel. Exactly one match field is
    supported (the column-qualified `MATCH` form).
    """

    fields: tuple[str, ...]
    match_fields: tuple[str, ...] = ()
    weights: dict[str, float] = field(default_factory=dict)
    preview: dict[str, str | None] = field(default_factory=dict)
    snippet: bool = True
    # EVID-1: rows are distinct records even when they share a URL, so RRF
    # fusion never collapses two rows of this table's own list.
    distinct_within_list: bool = False
    # EVID-1 / SRCH-1 fusion identity: rows of tables in the same group that
    # share a URL are ONE record in bm25_rrf fusion. None (the default) is
    # this table alone — its record list and its own passage list. A shared
    # URL never joins two tables unless a reviewed declaration puts them in
    # one group (data-steward "URL keys" item). None is declared today.
    fusion_group: str | None = None
    review: Review = GRANDFATHERED


@dataclass(frozen=True)
class PassageSearch:
    """Search on passages: a fragment table's FTS index rolled up to this
    (parent) table. Declared on the PARENT; the fragment table must itself be
    declared with `fragment_of` pointing back here."""

    fragment_table: str
    link: str  # fragment column referencing the parent key
    key: str  # parent key column
    fields: tuple[str, ...]  # columns the fragment index may contain
    snippet: bool = True
    review: Review = GRANDFATHERED


@dataclass(frozen=True)
class FragmentRoute:
    """Parent join for a fragment table (query_table's transparent join)."""

    parent_table: str
    parent_fk: str
    parent_pk: str
    order_by: str
    parent_match_order_by: str
    review: Review = GRANDFATHERED
    # EVID-1: the fragment column that pinpoints a passage inside its parent
    # (a paragraph number), or None when the fragments have no citable
    # pinpoint. A fragment row is cited as its parent's locator plus this
    # pinpoint; a blank pinpoint is omitted. Not part of `as_dict()` (the
    # derived FRAGMENT_PARENTS map keeps its 3171d2f shape).
    pinpoint: str | None = None

    def as_dict(self) -> dict[str, str]:
        return {
            "parent_table": self.parent_table,
            "parent_fk": self.parent_fk,
            "parent_pk": self.parent_pk,
            "order_by": self.order_by,
            "parent_match_order_by": self.parent_match_order_by,
        }


@dataclass(frozen=True)
class TableDecl:
    """One reviewed, public table."""

    database: str
    table: str
    description: str
    source_type: SourceType
    summary_origin: SummaryOrigin
    attribution: str
    fields: tuple[str, ...]  # permitted public columns (no internal identifiers)
    light: tuple[str, ...]  # explicit default projection, ⊆ fields
    review: Review = GRANDFATHERED
    # EVID-1: observed upstream columns that are deliberately NOT public
    # pending review (disputed text). Disjoint from `fields`, so no route can
    # return, select, sort, filter or describe them — a request naming one is
    # a request for a nonexistent column. Declared (rather than simply left
    # out) so that they are not reported as undeclared drift and so that a
    # search index holding one is handled by an explicit, reviewed rule
    # (`RecordSearch.match_fields`).
    withheld_fields: tuple[str, ...] = ()
    structured_query: bool = True
    date: DateSemantics | None = None
    citation: Citation | None = None
    content_policy: ContentPolicy | None = None
    url_column: str | None = None  # URL-fetch key (only where already reviewed)
    record_search: RecordSearch | None = None
    passage_search: PassageSearch | None = None
    fragment_of: FragmentRoute | None = None
    # EVID-1 lookup key: True when `url_column` holds one row per value (a
    # reviewed URL key), so `fetch` by that URL returns exactly the record.
    # False = not established: lookups use an exact `query_table` filter on
    # the citation locator, which returns every row sharing it (never an
    # arbitrary first duplicate).
    unique_url: bool = False
    # Per-table licence override as (name, url); None = the database licence.
    # The served `_license` stays per database (LICENSES); a table whose terms
    # differ is declared here first, so the difference is reviewable.
    license: tuple[str, str] | None = None

    @property
    def key(self) -> str:
        return f"{self.database}.{self.table}"

    @property
    def text_policy(self) -> str:
        """`allowed` / `process-only` from the content policy, else `unreviewed`."""
        return self.content_policy.redistribution if self.content_policy else "unreviewed"

    @property
    def operations(self) -> frozenset[Operation]:
        if self.review.status is ReviewStatus.WITHDRAWN:
            return frozenset()
        ops: set[Operation] = set()
        if self.structured_query:
            ops.add(Operation.STRUCTURED_QUERY)
        if self.record_search is not None:
            ops.add(Operation.SEARCH_RECORD)
        if self.passage_search is not None:
            ops.add(Operation.SEARCH_PASSAGE)
        if self.url_column is not None:
            ops.add(Operation.URL_FETCH)
        if self.fragment_of is not None:
            ops.add(Operation.PARENT_JOIN)
        return frozenset(ops)


@dataclass(frozen=True)
class WithheldTable:
    """An observed upstream table that is not public, and why."""

    database: str
    table: str
    reason: str
    review: Review
    parent_table: str | None = None  # fragment tables: the parent they attach to

    @property
    def key(self) -> str:
        return f"{self.database}.{self.table}"


@dataclass(frozen=True)
class DatabaseDecl:
    name: str
    description: str
    search_blurb: str
    license: tuple[str, str]  # (license_text, license_url) — index/metadata license
    license_status: LicenseStatus = LicenseStatus.CONFIGURED
    license_note: str = ""


@dataclass(frozen=True)
class Lookup:
    """How to look a record up directly (a public tool and its approved use)."""

    tool: str
    note: str


@dataclass(frozen=True)
class CollectionDecl:
    id: str
    label: str
    purpose: str
    source_type: SourceType
    database: str
    tables: tuple[str, ...]
    default_search: bool
    aliases: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
    lookups: tuple[Lookup, ...] = ()
    review: Review = GRANDFATHERED


@dataclass(frozen=True)
class Catalog:
    revision: str
    databases: tuple[DatabaseDecl, ...]
    tables: tuple[TableDecl, ...]
    withheld: tuple[WithheldTable, ...]
    collections: tuple[CollectionDecl, ...]

    # -- lookups -----------------------------------------------------------
    def table(self, database: str, table: str) -> TableDecl | None:
        for t in self.tables:
            if t.database == database and t.table == table:
                return t
        return None

    def tables_in(self, database: str) -> tuple[TableDecl, ...]:
        return tuple(t for t in self.tables if t.database == database)

    def withheld_in(self, database: str) -> tuple[WithheldTable, ...]:
        return tuple(w for w in self.withheld if w.database == database)

    def database(self, name: str) -> DatabaseDecl | None:
        return next((d for d in self.databases if d.name == name), None)

    def collection(self, collection_id: str) -> CollectionDecl | None:
        return next((c for c in self.collections if c.id == collection_id), None)

    def collection_for(self, database: str, table: str) -> CollectionDecl | None:
        return next(
            (c for c in self.collections if c.database == database and table in c.tables),
            None,
        )

    def license_for(self, database: str, table: str) -> tuple[str, str] | None:
        """Effective (name, url) licence of a declared table: its own override,
        else its database's. None when neither is declared."""
        decl = self.table(database, table)
        if decl is not None and decl.license is not None:
            return decl.license
        db = self.database(database)
        return db.license if db is not None else None

    def fusion_key(self, database: str, table: str) -> str:
        """EVID-1: the fusion identity group of `database.table` — its
        declared `RecordSearch.fusion_group`, else the table itself."""
        decl = self.table(database, table)
        rs = decl.record_search if decl is not None else None
        if rs is not None and rs.fusion_group:
            return rs.fusion_group
        return f"{database}.{table}"

    def public_decl(self, database: str, table: str) -> TableDecl | None:
        """The declaration if `database.table` has at least one operation."""
        decl = self.table(database, table)
        return decl if decl is not None and decl.operations else None

    # -- integrity ---------------------------------------------------------
    def fingerprint(self) -> str:
        """sha256 of the canonical JSON of every declaration EXCEPT the
        revision string. Pinned to the revision by a test, so a declaration
        cannot change without a reviewed revision bump."""
        body = {k: v for k, v in _canonical(self).items() if k != "revision"}
        blob = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def problems(self) -> list[str]:
        """Static integrity checks (empty list = sound). Run in CI."""
        out: list[str] = []
        db_names = {d.name for d in self.databases}
        seen: set[str] = set()
        for t in self.tables:
            k = t.key
            if k in seen:
                out.append(f"{k}: declared twice")
            seen.add(k)
            if t.database not in db_names:
                out.append(f"{k}: database not declared")
            if not t.description.strip():
                out.append(f"{k}: empty description")
            if not t.attribution.strip():
                out.append(f"{k}: empty attribution")
            if t.operations and not t.light:
                out.append(f"{k}: approved table without an explicit light projection")
            fields = set(t.fields)
            if len(fields) != len(t.fields):
                out.append(f"{k}: duplicate field")
            for c in t.light:
                if c not in fields:
                    out.append(f"{k}: light column {c} not a permitted field")
            if t.date is not None and t.date.column not in fields:
                out.append(f"{k}: date column not a permitted field")
            if t.url_column is not None and t.url_column not in fields:
                out.append(f"{k}: url column not a permitted field")
            if t.unique_url and t.url_column is None:
                out.append(f"{k}: unique_url without a url column")
            # EVID-1: no uncitable evidence. Every public table is cited
            # through a source locator: its own declared locator, or (for a
            # fragment route) its parent's.
            if t.operations and t.fragment_of is None:
                if t.citation is None or t.citation.locator is None:
                    out.append(f"{k}: public table without a citation locator")
            if t.citation is not None:
                for c in t.citation.placeholders():
                    if c not in fields:
                        out.append(f"{k}: citation placeholder {c} not a permitted field")
                if t.citation.locator is not None and t.citation.locator not in fields:
                    out.append(f"{k}: citation locator not a permitted field")
                for c in t.citation.optional_segments:
                    if c not in fields:
                        out.append(f"{k}: optional segment {c} not a permitted field")
            withheld = set(t.withheld_fields)
            if len(withheld) != len(t.withheld_fields):
                out.append(f"{k}: duplicate withheld field")
            for c in sorted(withheld & fields):
                out.append(f"{k}: field {c} is both public and withheld")
            if t.record_search is not None:
                rs = t.record_search
                for c in rs.fields:
                    if c not in fields and c not in withheld:
                        out.append(f"{k}: searchable field {c} not a permitted field")
                # EVID-1: search never matches on withheld text. An index
                # field that is withheld must be excluded from matching by an
                # explicit match_fields declaration.
                withheld_in_index = [c for c in rs.fields if c in withheld]
                if withheld_in_index and not rs.match_fields:
                    out.append(
                        f"{k}: index holds withheld field {withheld_in_index[0]} "
                        "but matching is not restricted (match_fields)"
                    )
                for c in rs.match_fields:
                    if c not in rs.fields:
                        out.append(f"{k}: match field {c} is not an index field")
                    elif c in withheld or c not in fields:
                        out.append(f"{k}: match field {c} is withheld")
                if len(rs.match_fields) > 1:
                    out.append(f"{k}: restricted matching supports exactly one match field")
                for c in rs.weights:
                    if c not in rs.fields:
                        out.append(f"{k}: weight for non-searchable field {c}")
                for c in rs.preview.values():
                    if c is not None and c not in fields:
                        out.append(f"{k}: preview column {c} not a permitted field")
            if t.passage_search is not None:
                ps = t.passage_search
                frag = self.table(t.database, ps.fragment_table)
                if frag is None or frag.fragment_of is None:
                    out.append(f"{k}: passage fragment table not declared as a fragment route")
                elif frag.fragment_of.parent_table != t.table:
                    out.append(f"{k}: passage fragment table points at another parent")
                elif frag.fragment_of.parent_fk != ps.link:
                    out.append(f"{k}: passage link differs from the fragment route key")
                if frag is not None:
                    for c in ps.fields:
                        if c not in frag.fields:
                            out.append(f"{k}: passage field {c} not a fragment field")
            if t.fragment_of is not None:
                parent = self.table(t.database, t.fragment_of.parent_table)
                if parent is None or not parent.operations:
                    out.append(f"{k}: fragment route parent is not public")
                elif parent.url_column is None:
                    out.append(f"{k}: fragment route parent has no URL column")
                if t.fragment_of.order_by not in fields:
                    out.append(f"{k}: fragment order column not a permitted field")
                pin = t.fragment_of.pinpoint
                if pin is not None and pin not in fields:
                    out.append(f"{k}: fragment pinpoint not a permitted field")
        for w in self.withheld:
            if w.key in seen:
                out.append(f"{w.key}: both declared and withheld")
            if not w.reason.strip():
                out.append(f"{w.key}: withheld without a reason")
        ids: set[str] = set()
        for c in self.collections:
            if c.id in ids:
                out.append(f"collection {c.id}: declared twice")
            ids.add(c.id)
            if not (c.label.strip() and c.purpose.strip()):
                out.append(f"collection {c.id}: empty label or purpose")
            for tn in c.tables:
                decl = self.table(c.database, tn)
                if decl is None or not decl.operations:
                    out.append(f"collection {c.id}: table {tn} is not public")
                elif decl.fragment_of is not None:
                    out.append(f"collection {c.id}: fragment table {tn} cannot be a member")
                elif not decl.structured_query and any(
                    lk.tool == "query_table" for lk in c.lookups
                ):
                    # The directory would point callers at a call that fails.
                    out.append(
                        f"collection {c.id}: query_table lookup but table {tn} "
                        "has no structured query"
                    )
        members = [(c.database, tn) for c in self.collections for tn in c.tables]
        if len(members) != len(set(members)):
            out.append("a table belongs to more than one collection")
        # SRCH-1: search is planned through collections only, so a searchable
        # table outside every collection would silently never be searched.
        member_set = set(members)
        for t in self.tables:
            searchable = t.record_search is not None or t.passage_search is not None
            if t.operations and searchable and (t.database, t.table) not in member_set:
                out.append(f"{t.key}: searchable table belongs to no collection")
        return out


def _canonical(obj):
    """JSON-ready, order-stable view of a declaration tree."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: _canonical(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, StrEnum):
        return obj.value
    if isinstance(obj, dict):
        return {str(k): _canonical(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_canonical(v) for v in obj]
    return obj


# ---------------------------------------------------------------------------
# Upstream snapshots (pure) — shared by the CI snapshot test, the runtime drift
# check and scripts/catalog_drift.py
# ---------------------------------------------------------------------------

_FTS_SHADOW_SUFFIXES = ("_config", "_data", "_docsize", "_idx")


def fts_index_columns(tables: list, fts_table: str) -> list[str] | None:
    """Indexed columns of FTS virtual table `fts_table`, in index order, or
    None when the sidecar is absent (index columns unknown → cannot be
    confined). `tables` holds objects or dicts with name/columns."""
    for t in tables:
        if _get(t, "name") == fts_table:
            cols = _get(t, "columns") or []
            return [c for c in cols if c not in (fts_table, "rank")]
    return None


def normalize_snapshot(tables: list) -> dict[str, dict]:
    """Reduce an upstream `/{db}.json` table list to names only:
    `{table: {"hidden": bool, "columns": [...], "fts_columns": [...] | None}}`.

    FTS virtual tables and their shadow tables are folded into the content
    table they index (as `fts_columns`). No counts, sizes or row data.
    """
    fts_names: set[str] = set()
    for t in tables:
        fts = _get(t, "fts_table")
        if fts and fts != _get(t, "name"):
            fts_names.add(fts)
    sidecars = set(fts_names)
    for name in fts_names:
        sidecars.update(name + suffix for suffix in _FTS_SHADOW_SUFFIXES)
    out: dict[str, dict] = {}
    for t in tables:
        name = _get(t, "name")
        if name in sidecars:
            continue
        fts = _get(t, "fts_table")
        out[name] = {
            "hidden": bool(_get(t, "hidden")),
            "columns": list(_get(t, "columns") or []),
            "fts_columns": (fts_index_columns(tables, fts) if fts and fts != name else None),
        }
    return out


def _get(obj, name: str):
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


# ---------------------------------------------------------------------------
# Drift (pure)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Drift:
    """Differences between the catalog and one upstream database summary.

    Names are for operators only (scripts/catalog_drift.py). The runtime log
    event carries counts and a fingerprint, never these names.
    """

    database: str
    undeclared_tables: tuple[str, ...] = ()
    undeclared_columns: tuple[str, ...] = ()  # "table.column"
    unconfined_indexes: tuple[str, ...] = ()  # "table:record" / "table:passage"
    missing_tables: tuple[str, ...] = ()  # absent OR hidden upstream (unavailable)
    missing_columns: tuple[str, ...] = ()  # "table.column" (fields and join keys)
    missing_indexes: tuple[str, ...] = ()  # "table:record" / "table:passage"

    def __bool__(self) -> bool:
        return any(
            (
                self.undeclared_tables,
                self.undeclared_columns,
                self.unconfined_indexes,
                self.missing_tables,
                self.missing_columns,
                self.missing_indexes,
            )
        )

    def items(self) -> list[str]:
        out: list[str] = []
        for kind in (
            "undeclared_tables",
            "undeclared_columns",
            "unconfined_indexes",
            "missing_tables",
            "missing_columns",
            "missing_indexes",
        ):
            out.extend(f"{kind}:{name}" for name in getattr(self, kind))
        return out

    def fingerprint(self) -> str:
        blob = "\n".join([self.database, *sorted(self.items())])
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def channel_confined(index_columns: list[str] | None, allowed: tuple[str, ...]) -> bool:
    """True when a search channel's live index is known AND holds only
    approved fields. Unknown (None) or empty index columns cannot be confined."""
    return bool(index_columns) and set(index_columns) <= set(allowed)


def compute_drift(
    catalog: Catalog,
    database: str,
    tables: list,
    hidden_columns_for,
) -> Drift:
    """Compare one database's upstream table list with the catalog.

    `hidden_columns_for(database, table)` supplies the withheld internal
    identifiers (config.HIDDEN_COLUMNS) so they are not reported as drift.
    """
    snap = normalize_snapshot(tables)
    known = {t.table for t in catalog.tables_in(database)} | {
        w.table for w in catalog.withheld_in(database)
    }
    undeclared_tables: list[str] = []
    undeclared_columns: list[str] = []
    unconfined: list[str] = []
    missing_tables: list[str] = []
    missing_columns: list[str] = []
    missing_indexes: list[str] = []
    for name, info in snap.items():
        if name not in known and not info["hidden"]:
            undeclared_tables.append(name)
    for decl in catalog.tables_in(database):
        if not decl.operations:
            continue
        info = snap.get(decl.table)
        # A declared table that upstream hides is unavailable exactly like a
        # missing one: runtime access is already closed, the report says so.
        if info is None or info["hidden"]:
            missing_tables.append(decl.table)
            continue
        permitted = set(decl.fields) | hidden_columns_for(database, decl.table)
        undeclared_columns.extend(
            f"{decl.table}.{c}" for c in info["columns"] if c not in permitted
        )
        missing_columns.extend(f"{decl.table}.{c}" for c in decl.fields if c not in info["columns"])
        if decl.record_search is not None:
            idx = info["fts_columns"]
            if idx is None:
                missing_indexes.append(f"{decl.table}:record")
            elif not channel_confined(idx, decl.record_search.fields):
                unconfined.append(f"{decl.table}:record")
            # EVID-1: a restricted channel also closes when a match field
            # left the index (config_lookup._record_channel_open).
            if idx is not None and any(c not in idx for c in decl.record_search.match_fields):
                missing_indexes.append(f"{decl.table}:record")
        if decl.passage_search is not None:
            frag = snap.get(decl.passage_search.fragment_table)
            # A hidden passage backing table closes the channel (unavailable).
            idx = frag["fts_columns"] if frag and not frag["hidden"] else None
            if idx is None:
                missing_indexes.append(f"{decl.table}:passage")
            elif not channel_confined(idx, decl.passage_search.fields):
                unconfined.append(f"{decl.table}:passage")
    missing_columns.extend(_missing_join_keys(catalog, database, snap))
    return Drift(
        database=database,
        undeclared_tables=tuple(sorted(undeclared_tables)),
        undeclared_columns=tuple(sorted(undeclared_columns)),
        unconfined_indexes=tuple(sorted(unconfined)),
        missing_tables=tuple(sorted(missing_tables)),
        missing_columns=tuple(sorted(set(missing_columns))),
        missing_indexes=tuple(sorted(missing_indexes)),
    )


def join_key_columns(decl: TableDecl) -> tuple[tuple[str, str], ...]:
    """`(table, column)` pairs that `decl`'s join routes read upstream and
    that `problems()` does not require to be public fields: the parent
    join's `parent_fk` (on the fragment), `parent_pk` and
    `parent_match_order_by` (on the parent), and a passage route's `key` (on
    the parent) and `link` (on the fragment). The runtime gate
    (config_lookup.public_surface) closes the route when a key is absent;
    the parent-match sort column is read by the join call itself."""
    out: list[tuple[str, str]] = []
    fr = decl.fragment_of
    if fr is not None:
        out += [
            (decl.table, fr.parent_fk),
            (fr.parent_table, fr.parent_pk),
            (fr.parent_table, fr.parent_match_order_by),
        ]
    ps = decl.passage_search
    if ps is not None:
        out += [(decl.table, ps.key), (ps.fragment_table, ps.link)]
    return tuple(out)


def _missing_join_keys(catalog: Catalog, database: str, snap: dict[str, dict]) -> list[str]:
    """R11: declared join keys absent upstream, as "table.column". A key on a
    table that is absent or hidden is not listed: that table (or the channel
    it backs) is already reported as unavailable."""
    out: list[str] = []
    for decl in catalog.tables_in(database):
        if not decl.operations:
            continue
        for table, column in join_key_columns(decl):
            info = snap.get(table)
            if info is None or info["hidden"]:
                continue
            if column not in info["columns"]:
                out.append(f"{table}.{column}")
    return out
