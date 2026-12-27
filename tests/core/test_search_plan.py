"""SRCH-1 — the frozen search plan (pure; no upstream, no tool call).

Acceptance-matrix row 04, plan half: default, empty database list, explicit
database, collection, duplicates; mixed selectors, unknown IDs, query-only
selection and oversized scope reject; the 32-pair cap fits every supported
scope; one collection's plan does not change as unrelated collections grow.
"""

from __future__ import annotations

import dataclasses
import itertools

import pytest

from mcp_zeeker import config
from mcp_zeeker.core import search as core_search
from mcp_zeeker.core.catalog import RecordSearch, SourceType, SummaryOrigin, TableDecl
from mcp_zeeker.core.datasette_client import DatabaseSummary
from mcp_zeeker.core.search import ChannelClosed, declared_search_targets, resolve_plan
from mcp_zeeker.core.search_plan import (
    MAX_COLLECTION_IDS,
    Channel,
    PlanTarget,
    ScopeProblem,
    ScopeRejected,
    Selector,
    UnknownDatabase,
    build_search_plan,
    query_only_collection_ids,
    searchable_collection_ids,
)
from mcp_zeeker.core.visibility import _INVALID_SCOPE_MESSAGES
from tests.perf.catalog_upstream import snapshot_payload, synthetic_catalog

# Evidence runs without the test-stub FTS sidecar synthesis.
pytestmark = pytest.mark.strict_fts_index

CATALOG = config.CATALOG
MODES = [("legacy", False), ("bm25", True), ("bm25_rrf", True)]
SEARCHABLE = (
    "judgments",
    "case-notes",
    "commentary",
    "headlines",
    "enforcement",
    "guidance",
    "newsrooms",
    "hansard",
)


def plan(*, databases=None, collections=None, passages=False, catalog=CATALOG, max_targets=None):
    return build_search_plan(
        catalog,
        databases=databases,
        collections=collections,
        allowed_databases=config.ALLOWED_DATABASES,
        passages=passages,
        max_targets=config.SEARCH_MAX_PLAN_TARGETS if max_targets is None else max_targets,
        denylist=config.SEARCH_DENYLIST_PATTERNS,
    )


def _summary(db: str) -> DatabaseSummary:
    return DatabaseSummary.model_validate(snapshot_payload(db))


# ---------------------------------------------------------------------------
# Parity with the pre-plan dispatch (the byte-identity argument for legacy calls)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("ranking", "passages"), MODES)
@pytest.mark.parametrize("db", config.ALLOWED_DATABASES)
def test_database_plan_equals_the_declared_targets_of_that_database(
    db, ranking, passages, monkeypatch
) -> None:
    """For every database and ranking mode, the plan for `databases=[db]` is
    exactly what the pre-plan handler dispatched: every open record and
    passage channel of the database under the full reviewed snapshot."""
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    live = declared_search_targets(db, _summary(db))
    assert not live.skipped, "the reviewed snapshot opens every declared channel"
    expected = {(r.table, Channel.RECORD) for r in live.records}
    expected |= {(p.parent_table, Channel.PASSAGE) for p in live.passages}
    got = {(t.table, t.channel) for t in plan(databases=[db], passages=passages).targets}
    assert got == expected
    assert all(t.database == db for t in plan(databases=[db], passages=passages).targets)


@pytest.mark.parametrize(("ranking", "passages"), MODES)
def test_resolved_dispatch_order_is_the_legacy_order(ranking, passages, monkeypatch) -> None:
    """Records first (databases alphabetically, upstream table order), then
    passages in the same order — what `fan_out_search` was seeded with before."""
    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    p = plan(databases=list(config.ALLOWED_DATABASES), passages=passages)
    summaries = {db: _summary(db) for db in p.databases}
    resolved = resolve_plan(p, summaries)
    assert [r.target for r in resolved] == list(p.targets)
    order = core_search.dispatch_order(resolved, summaries)
    legacy_records, legacy_passages = [], []
    for db in sorted(config.ALLOWED_DATABASES):
        live = declared_search_targets(db, summaries[db])
        legacy_records += [(db, r.table, Channel.RECORD) for r in live.records]
        legacy_passages += [(db, f.parent_table, Channel.PASSAGE) for f in live.passages]
    assert [(r.target.database, r.target.table, r.target.channel) for r in order] == (
        legacy_records + legacy_passages
    )


# ---------------------------------------------------------------------------
# The three selectors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("passages", [False, True])
def test_default_plan_is_the_three_core_databases(passages) -> None:
    default = plan(passages=passages)
    assert default.selector is Selector.DEFAULT
    assert default.databases == tuple(sorted(config.SEARCH_DEFAULT_DATABASES))
    assert default.databases == ("sg-law-cookies", "sglawwatch", "zeeker-judgements")
    assert default.collections == ("judgments", "case-notes", "commentary", "headlines")
    # Today the default collections are every searchable collection of the
    # default databases: a default search and an explicit search of those
    # three databases ask for the same targets.
    explicit = plan(databases=list(config.SEARCH_DEFAULT_DATABASES), passages=passages)
    assert default.targets == explicit.targets


@pytest.mark.parametrize("empty", [None, [], ()])
def test_null_or_empty_databases_is_the_default_search(empty) -> None:
    assert plan(databases=empty) == plan()


def test_explicit_database_searches_its_searchable_collections_only() -> None:
    p = plan(databases=["pdpc"], passages=True)
    assert p.selector is Selector.DATABASES
    assert p.databases == ("pdpc",)
    assert p.collections == ("enforcement", "guidance")
    assert p.targets == (
        PlanTarget("enforcement", "pdpc", "enforcement_decisions", Channel.RECORD),
        PlanTarget("enforcement", "pdpc", "enforcement_decisions", Channel.PASSAGE),
        PlanTarget("guidance", "pdpc", "guidance_by_topic", Channel.RECORD),
        PlanTarget("guidance", "pdpc", "regulatory_guidance", Channel.RECORD),
    )
    # A query-only collection of a searched database is simply not planned.
    judgments = plan(databases=["zeeker-judgements"], passages=True)
    assert judgments.collections == ("judgments",)
    assert "citation_principles" not in {t.table for t in judgments.targets}


def test_collection_scope_names_only_that_collection() -> None:
    p = plan(collections=["enforcement"], passages=True)
    assert p.selector is Selector.COLLECTIONS
    assert p.collections == ("enforcement",)
    assert {t.table for t in p.targets} == {"enforcement_decisions"}
    assert p.channels == (Channel.RECORD, Channel.PASSAGE)
    legacy = plan(collections=["enforcement"], passages=False)
    assert legacy.channels == (Channel.RECORD,)
    assert [t.channel for t in legacy.targets] == [Channel.RECORD]


def test_headline_workflow_guidance_and_enforcement_stay_in_pdpc() -> None:
    p = plan(collections=["guidance", "enforcement"])
    assert p.databases == ("pdpc",)
    assert p.collections == ("enforcement", "guidance")  # catalog order
    assert {t.collection for t in p.targets} == {"guidance", "enforcement"}


def test_duplicates_and_order_canonicalise() -> None:
    once = plan(collections=["guidance", "enforcement"], passages=True)
    assert plan(collections=["enforcement", "guidance", "guidance"], passages=True) == once
    assert plan(collections=["guidance"] * MAX_COLLECTION_IDS) == plan(collections=["guidance"])
    assert plan(databases=["pdpc", "pdpc"]) == plan(databases=["pdpc"])


@pytest.mark.parametrize("passages", [False, True])
def test_every_tuple_appears_once_and_passages_name_the_public_parent(passages) -> None:
    p = plan(collections=list(SEARCHABLE), passages=passages)
    assert len(set(p.targets)) == len(p.targets)
    assert p.revision == config.CATALOG_REVISION
    for t in p.targets:
        decl = CATALOG.table(t.database, t.table)
        assert decl is not None and decl.operations, t
        assert decl.fragment_of is None, "a fragment table is never a plan target"
        assert not t.table.endswith(("_fragments", "_fts"))
        assert CATALOG.collection_for(t.database, t.table).id == t.collection


def test_searchable_and_query_only_ids() -> None:
    assert searchable_collection_ids(CATALOG) == SEARCHABLE
    assert query_only_collection_ids(CATALOG) == ("citing-cases",)


# ---------------------------------------------------------------------------
# Rejections (all before dispatch — the builder is pure)
# ---------------------------------------------------------------------------


def _rejected(**kwargs) -> ScopeProblem:
    with pytest.raises(ScopeRejected) as exc:
        plan(**kwargs)
    return exc.value.problem


def test_empty_and_oversized_collection_lists_are_rejected() -> None:
    assert _rejected(collections=[]) is ScopeProblem.COLLECTION_COUNT
    ten = ["guidance"] * (MAX_COLLECTION_IDS + 1)  # counted BEFORE deduplication
    assert _rejected(collections=ten) is ScopeProblem.COLLECTION_COUNT
    assert plan(collections=["guidance"] * MAX_COLLECTION_IDS)


def test_both_selectors_are_rejected_including_an_empty_databases() -> None:
    assert _rejected(databases=["pdpc"], collections=["guidance"]) is ScopeProblem.BOTH_SELECTORS
    # PRD SRCH-1: any non-null `databases` with `collections` is two selectors.
    assert _rejected(databases=[], collections=["guidance"]) is ScopeProblem.BOTH_SELECTORS
    assert _rejected(databases=(), collections=["guidance"]) is ScopeProblem.BOTH_SELECTORS
    # Without `collections`, an empty `databases` still means the default scope.
    assert plan(databases=[]) == plan()


@pytest.mark.parametrize("bad", ["nope", "Guidance", "guidance ", "pdpc", "", "PDPC guidance"])
def test_unknown_collection_ids_are_rejected(bad) -> None:
    """IDs match exactly: no case folding, trimming, aliases or database names."""
    assert _rejected(collections=["guidance", bad]) is ScopeProblem.UNKNOWN_COLLECTION


def test_query_only_collection_is_rejected() -> None:
    assert _rejected(collections=["citing-cases"]) is ScopeProblem.QUERY_ONLY_COLLECTION
    assert (
        _rejected(collections=["judgments", "citing-cases"]) is ScopeProblem.QUERY_ONLY_COLLECTION
    )


def test_validation_order() -> None:
    # count → both selectors → unknown ID → query-only → (database) → too broad
    assert _rejected(collections=[], databases=["pdpc"]) is ScopeProblem.COLLECTION_COUNT
    assert _rejected(collections=["nope"], databases=["pdpc"]) is ScopeProblem.BOTH_SELECTORS
    assert _rejected(collections=["citing-cases", "nope"]) is ScopeProblem.UNKNOWN_COLLECTION
    assert (
        _rejected(collections=["citing-cases"], max_targets=0) is ScopeProblem.QUERY_ONLY_COLLECTION
    )
    assert _rejected(collections=["guidance"], max_targets=1) is ScopeProblem.TOO_BROAD


def test_unknown_database_is_preserved_and_names_the_first_offender() -> None:
    with pytest.raises(UnknownDatabase) as exc:
        plan(databases=["pdpc", "nope", "also-nope"])
    assert exc.value.database == "nope"
    assert str(exc.value) == "unknown database"  # the name is carried, not formatted


def test_rejection_carries_no_request_text() -> None:
    marker = "SECRET_COLLECTION_MARKER_41d7"
    with pytest.raises(ScopeRejected) as exc:
        plan(collections=[marker])
    assert marker not in str(exc.value) and marker not in repr(exc.value)


def test_fixed_literals_cover_every_problem_and_name_the_query_only_collections() -> None:
    assert set(_INVALID_SCOPE_MESSAGES) == set(ScopeProblem)
    for message in _INVALID_SCOPE_MESSAGES.values():
        assert message.startswith("invalid_query: ")
        assert "{" not in message and "%" not in message
    for cid in query_only_collection_ids(CATALOG):
        assert cid in _INVALID_SCOPE_MESSAGES[ScopeProblem.QUERY_ONLY_COLLECTION]
    assert "query_table" in _INVALID_SCOPE_MESSAGES[ScopeProblem.QUERY_ONLY_COLLECTION]
    assert (
        'list_databases(view="collections")'
        in (_INVALID_SCOPE_MESSAGES[ScopeProblem.UNKNOWN_COLLECTION])
    )


# ---------------------------------------------------------------------------
# The 32-pair cap
# ---------------------------------------------------------------------------


def test_cap_is_32() -> None:
    assert config.SEARCH_MAX_PLAN_TARGETS == 32


@pytest.mark.parametrize("passages", [False, True])
def test_every_supported_scope_fits_the_cap(passages) -> None:
    """Default search, every single collection, every single database, EVERY
    legacy database combination and all searchable collections fit. Re-run
    before approving a new feed (SRCH-1)."""
    sizes = {"default": len(plan(passages=passages).targets)}
    for cid in SEARCHABLE:
        sizes[f"collection:{cid}"] = len(plan(collections=[cid], passages=passages).targets)
    dbs = list(config.ALLOWED_DATABASES)
    for n in range(1, len(dbs) + 1):
        for combo in itertools.combinations(dbs, n):
            sizes["databases:" + ",".join(combo)] = len(
                plan(databases=list(combo), passages=passages).targets
            )
    sizes["all searchable collections"] = len(
        plan(collections=list(SEARCHABLE), passages=passages).targets
    )
    assert all(0 < n <= config.SEARCH_MAX_PLAN_TARGETS for n in sizes.values()), sizes
    # The numbers the config comment states.
    assert sizes["default"] == (9 if passages else 7)
    assert max(sizes.values()) == (22 if passages else 19)
    assert sizes["collection:newsrooms"] == 8
    all_dbs = "databases:" + ",".join(dbs)
    assert sizes[all_dbs] == sizes["all searchable collections"]


def test_all_nine_collections_is_rejected_as_query_only_not_as_too_broad() -> None:
    nine = [c.id for c in CATALOG.collections]
    assert len(nine) == 9
    assert _rejected(collections=nine, passages=True) is ScopeProblem.QUERY_ONLY_COLLECTION


def test_oversized_plan_is_rejected_never_truncated() -> None:
    big = synthetic_catalog(CATALOG, collections=9, tables_per_collection=4)
    ids = [f"syn-{i}" for i in range(9)]
    assert len(plan(collections=ids[:8], catalog=big).targets) == 32  # exactly at the cap
    assert _rejected(collections=ids, catalog=big) is ScopeProblem.TOO_BROAD  # 36 > 32
    # The legacy selector is capped too: that database now holds 8 + 36 targets.
    assert _rejected(databases=["sg-gov-newsrooms"], catalog=big) is ScopeProblem.TOO_BROAD


@pytest.mark.parametrize("passages", [False, True])
def test_one_collection_plan_is_stable_as_unrelated_collections_grow(passages) -> None:
    """PERF-1: one approved collection has a stable dispatch count as
    unrelated collections grow (10x the catalog, same and other databases)."""
    grown = synthetic_catalog(CATALOG, collections=90, tables_per_collection=2)
    grown = synthetic_catalog(
        grown, collections=30, tables_per_collection=3, database="pdpc", prefix="other"
    )
    assert len(grown.collections) >= 10 * len(CATALOG.collections)
    for cid in SEARCHABLE:
        before = plan(collections=[cid], passages=passages)
        after = plan(collections=[cid], passages=passages, catalog=grown)
        assert after.targets == before.targets, cid
        assert after.databases == before.databases
    # The default search does not grow either: new collections are not default.
    assert plan(passages=passages, catalog=grown).targets == plan(passages=passages).targets


# ---------------------------------------------------------------------------
# A table is searched only through a collection
# ---------------------------------------------------------------------------


def _orphan_catalog():
    orphan = TableDecl(
        database="pdpc",
        table="orphan_feed",
        description="declared searchable, in no collection",
        source_type=SourceType.REFERENCE_MATERIAL,
        summary_origin=SummaryOrigin.UNKNOWN,
        attribution="test",
        fields=("title", "source_url"),
        light=("title", "source_url"),
        record_search=RecordSearch(fields=("title",)),
    )
    return dataclasses.replace(CATALOG, tables=(*CATALOG.tables, orphan))


def test_a_searchable_table_outside_every_collection_is_never_planned() -> None:
    catalog = _orphan_catalog()
    for kwargs in ({}, {"databases": ["pdpc"]}, {"collections": ["enforcement", "guidance"]}):
        assert "orphan_feed" not in {t.table for t in plan(catalog=catalog, **kwargs).targets}


def test_catalog_integrity_reports_a_searchable_table_without_a_collection() -> None:
    assert CATALOG.problems() == []
    assert "pdpc.orphan_feed: searchable table belongs to no collection" in (
        _orphan_catalog().problems()
    )


# ---------------------------------------------------------------------------
# Resolution keeps one entry per planned target
# ---------------------------------------------------------------------------


def test_resolution_never_shortens_the_plan_and_keeps_the_cause(monkeypatch) -> None:
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25_rrf")
    payload = snapshot_payload("pdpc")
    tables = {t["name"]: t for t in payload["tables"]}
    # regulatory_guidance: no index. guidance_by_topic: index holds an
    # undeclared column. enforcement_decisions: table gone.
    tables["regulatory_guidance"]["fts_table"] = None
    tables["guidance_by_topic_fts"]["columns"].insert(0, "body_text")
    payload["tables"] = [
        t
        for t in payload["tables"]
        if t["name"] not in ("regulatory_guidance_fts", "enforcement_decisions")
    ]
    p = plan(databases=["pdpc"], passages=True)
    resolved = resolve_plan(p, {"pdpc": DatabaseSummary.model_validate(payload)})
    assert [r.target for r in resolved] == list(p.targets)
    causes = {(r.target.table, r.target.channel): r.closed for r in resolved}
    assert causes == {
        ("enforcement_decisions", Channel.RECORD): ChannelClosed.SOURCE_MISSING,
        ("enforcement_decisions", Channel.PASSAGE): ChannelClosed.SOURCE_MISSING,
        ("guidance_by_topic", Channel.RECORD): ChannelClosed.INDEX_UNCONFINED,
        ("regulatory_guidance", Channel.RECORD): ChannelClosed.INDEX_MISSING,
    }
    assert core_search.dispatch_order(resolved, {"pdpc": _summary("pdpc")}) == []
