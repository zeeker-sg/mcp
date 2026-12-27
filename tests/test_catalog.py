"""Acceptance-matrix row 02 (CAT-1) and the catalog's static integrity (PUB-1).

- Every table and column in the reviewed upstream snapshot is classified:
  approved (declared field), or withheld with a reason.
- The catalog references nothing absent from the snapshot, and every declared
  search channel is confined on the snapshot (no channel is blocked live).
- The declarations are pinned to CATALOG_REVISION by a content hash.
- The nine public collection IDs, their default membership, descriptions,
  source types, text policies and operation flags.
- An unreviewed (withheld) direct route and a missing route give
  byte-identical errors on every tool.
- Hand-written maps that stay hand-written are two-way consistent with it.
"""

from __future__ import annotations

import copy
import json
import pathlib

import httpx
import pytest

from mcp_zeeker import config
from mcp_zeeker.core.catalog import (
    Operation,
    ReviewStatus,
    SourceType,
    SummaryOrigin,
    channel_confined,
)
from mcp_zeeker.core.config_lookup import hidden_columns_for, public_surface
from mcp_zeeker.core.datasette_client import DatabaseSummary
from tests.perf.harness import FakeUpstream, freeze_retrieved_at

# Acceptance evidence runs without the test-stub FTS sidecar synthesis.
pytestmark = pytest.mark.strict_fts_index

_FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "catalog"
SNAPSHOT = json.loads((_FIXTURES / "schema_snapshot.json").read_text())["databases"]
PINS = json.loads((_FIXTURES / "revision_pins.json").read_text())
CATALOG = config.CATALOG


def _snapshot_payload(db: str) -> dict:
    """Re-expand the names-only snapshot into a Datasette /{db}.json payload
    (content tables + hidden FTS sidecars)."""
    tables = []
    for name, info in SNAPSHOT[db]["tables"].items():
        fts = f"{name}_fts" if info["fts_columns"] is not None else None
        tables.append(
            {
                "name": name,
                "hidden": info["hidden"],
                "count": 1,
                "columns": list(info["columns"]),
                "primary_keys": ["id"] if "id" in info["columns"] else [],
                "fts_table": fts,
            }
        )
        if fts:
            tables.append(
                {
                    "name": fts,
                    "hidden": True,
                    "count": None,
                    "columns": [*info["fts_columns"], fts, "rank"],
                    "primary_keys": [],
                    "fts_table": fts,
                }
            )
    return {"tables": tables}


def _snapshot_summary(db: str) -> DatabaseSummary:
    return DatabaseSummary.model_validate(_snapshot_payload(db))


# ---------------------------------------------------------------------------
# Static integrity and revision pin
# ---------------------------------------------------------------------------


def test_catalog_has_no_integrity_problems() -> None:
    assert CATALOG.problems() == []


def test_declarations_are_pinned_to_the_revision() -> None:
    """Changing any declaration changes the fingerprint: bump CATALOG_REVISION
    and add a reviewed pin in tests/fixtures/catalog/revision_pins.json."""
    assert PINS.get(config.CATALOG_REVISION) == CATALOG.fingerprint(), (
        "catalog declarations changed without a CATALOG_REVISION bump + pin; "
        f"fingerprint is {CATALOG.fingerprint()}"
    )


def test_revision_pins_are_unique() -> None:
    assert len(set(PINS.values())) == len(PINS)


def test_no_reviewer_is_invented() -> None:
    """No data-steward approval is recorded yet: every reviewer is unassigned."""
    reviews = [t.review for t in CATALOG.tables]
    reviews += [w.review for w in CATALOG.withheld]
    reviews += [c.review for c in CATALOG.collections]
    for t in CATALOG.tables:
        for ch in (t.record_search, t.passage_search, t.fragment_of):
            if ch is not None:
                reviews.append(ch.review)
    assert all(r.reviewer is None for r in reviews)


def test_pending_items_are_exactly_the_guidance_search_opening() -> None:
    pending = sorted(
        t.key
        for t in CATALOG.tables
        if t.record_search is not None and t.record_search.review.status is ReviewStatus.PENDING
    )
    assert pending == ["pdpc.guidance_by_topic", "pdpc.regulatory_guidance"]
    for key in pending:
        t = CATALOG.table(*key.split("."))
        # Maintainer decision (27 December 2026): the summary is shown like an
        # enforcement decision summary. Still restricted: no passage, no fetch.
        assert t.record_search.preview.get("summary") == "summary"
        assert t.record_search.snippet is True
        assert t.passage_search is None
        assert Operation.URL_FETCH not in t.operations


# ---------------------------------------------------------------------------
# Snapshot classification (row 02: "classify all observed entries")
# ---------------------------------------------------------------------------


def _visible_snapshot_tables() -> list[tuple[str, str]]:
    return [
        (db, name)
        for db, d in SNAPSHOT.items()
        for name, info in d["tables"].items()
        if not info["hidden"]
    ]


def test_snapshot_covers_every_allowed_database() -> None:
    assert set(SNAPSHOT) == set(config.ALLOWED_DATABASES)


@pytest.mark.parametrize(
    ("db", "table"), [(db, t) for db, d in SNAPSHOT.items() for t in d["tables"]]
)
def test_every_snapshot_table_is_classified(db: str, table: str) -> None:
    decl = CATALOG.table(db, table)
    withheld = [w for w in CATALOG.withheld if w.database == db and w.table == table]
    assert (decl is not None and decl.operations) or withheld, f"{db}.{table} unclassified"
    for w in withheld:
        assert w.reason.strip()


def test_visible_entries_at_3171d2f_are_all_classified() -> None:
    """The 29 tables visible at 3171d2f (non-hidden, minus the platform
    bookkeeping tables) are each either approved or withheld with a reason."""
    platform = {"_zeeker_schemas", "_zeeker_updates"}
    observed = [(db, t) for db, t in _visible_snapshot_tables() if t not in platform]
    assert len(observed) == 29
    approved = [(db, t) for db, t in observed if CATALOG.public_decl(db, t)]
    withheld = [(db, t) for db, t in observed if not CATALOG.public_decl(db, t)]
    assert len(approved) == 23
    assert sorted(f"{db}.{t}" for db, t in withheld) == [
        "pdpc._pdpc_detail_backfill",
        "pdpc.guidance_by_topic_fragments",
        "pdpc.regulatory_guidance_fragments",
        "sg-law-cookies.unresolved_terms",
        "sglawwatch.commentaries_fragments",
        "zeeker-judgements._zeeker_provenance",
    ]


@pytest.mark.parametrize("key", [t.key for t in CATALOG.tables if t.operations])
def test_every_column_of_an_approved_table_is_classified(key: str) -> None:
    decl = CATALOG.table(*key.split(".", 1))
    snap = SNAPSHOT[decl.database]["tables"][decl.table]
    hidden = hidden_columns_for(decl.database, decl.table)
    unclassified = [c for c in snap["columns"] if c not in decl.fields and c not in hidden]
    assert unclassified == []
    # Approved and withheld never overlap.
    assert not set(decl.fields) & hidden


@pytest.mark.parametrize("key", [t.key for t in CATALOG.tables if t.operations])
def test_catalog_references_nothing_absent_from_the_snapshot(key: str) -> None:
    decl = CATALOG.table(*key.split(".", 1))
    tables = SNAPSHOT[decl.database]["tables"]
    assert decl.table in tables
    assert set(decl.fields) <= set(tables[decl.table]["columns"])
    if decl.record_search is not None:
        assert tables[decl.table]["fts_columns"] is not None
        assert channel_confined(tables[decl.table]["fts_columns"], decl.record_search.fields)
    if decl.passage_search is not None:
        frag = tables[decl.passage_search.fragment_table]
        assert decl.passage_search.link in frag["columns"]
        assert channel_confined(frag["fts_columns"], decl.passage_search.fields)


def test_withheld_tables_exist_in_the_snapshot() -> None:
    """Platform bookkeeping tables are withheld in every database pre-emptively;
    every other withheld entry names a table actually observed upstream."""
    for w in CATALOG.withheld:
        if w.table in ("_zeeker_schemas", "_zeeker_updates"):
            continue
        assert w.table in SNAPSHOT[w.database]["tables"], w.key


@pytest.mark.parametrize("db", config.ALLOWED_DATABASES)
def test_resolver_opens_every_declared_operation_on_the_snapshot(db: str) -> None:
    surface = public_surface(db, _snapshot_summary(db))
    declared = {t.table: t for t in CATALOG.tables_in(db) if t.operations}
    assert set(surface) == set(declared)
    for name, pt in surface.items():
        assert pt.operations == declared[name].operations, name


def test_differently_cased_upstream_name_is_simply_undeclared() -> None:
    payload = _snapshot_payload("zeeker-judgements")
    for t in payload["tables"]:
        if t["name"] == "judgments":
            t["name"] = "Judgments"
    surface = public_surface("zeeker-judgements", DatabaseSummary.model_validate(payload))
    assert "Judgments" not in surface and "judgments" not in surface


def test_record_index_holding_an_unapproved_column_blocks_only_that_channel() -> None:
    payload = _snapshot_payload("sglawwatch")
    for t in payload["tables"]:
        if t["name"] == "headlines_fts":
            t["columns"].insert(0, "text")  # body text, not a declared search field
    surface = public_surface("sglawwatch", DatabaseSummary.model_validate(payload))
    assert Operation.SEARCH_RECORD not in surface["headlines"].operations
    assert {Operation.STRUCTURED_QUERY, Operation.URL_FETCH} <= surface["headlines"].operations
    assert Operation.SEARCH_RECORD in surface["commentaries"].operations


@pytest.mark.strict_fts_index
def test_missing_index_sidecar_blocks_the_channel() -> None:
    payload = _snapshot_payload("sglawwatch")
    payload["tables"] = [t for t in payload["tables"] if t["name"] != "headlines_fts"]
    surface = public_surface("sglawwatch", DatabaseSummary.model_validate(payload))
    assert Operation.SEARCH_RECORD not in surface["headlines"].operations


# ---------------------------------------------------------------------------
# Collections (CAT-1)
# ---------------------------------------------------------------------------

NINE = (
    "judgments",
    "citing-cases",
    "case-notes",
    "commentary",
    "headlines",
    "enforcement",
    "guidance",
    "newsrooms",
    "hansard",
)


def test_nine_public_collection_ids() -> None:
    assert tuple(c.id for c in CATALOG.collections) == NINE


def test_default_membership_matches_the_default_search_scope() -> None:
    default = {c.id for c in CATALOG.collections if c.default_search}
    assert default == {"judgments", "case-notes", "commentary", "headlines"}
    assert set(config.SEARCH_DEFAULT_DATABASES) == {
        c.database for c in CATALOG.collections if c.default_search
    }


@pytest.mark.parametrize("cid", NINE)
def test_collection_facts(cid: str) -> None:
    c = CATALOG.collection(cid)
    assert c.label.strip() and c.purpose.strip()
    assert isinstance(c.source_type, SourceType)
    assert c.tables
    for name in c.tables:
        t = CATALOG.public_decl(c.database, name)
        assert t is not None and t.fragment_of is None
        assert t.description.strip()
        assert t.attribution.strip()
        assert isinstance(t.summary_origin, SummaryOrigin)
        assert t.text_policy in {"allowed", "process-only", "unreviewed"}
        assert Operation.STRUCTURED_QUERY in t.operations


def test_operation_flags() -> None:
    ops = {t.key: t.operations for t in CATALOG.tables if t.operations}
    assert Operation.SEARCH_RECORD not in ops["zeeker-judgements.citation_principles"]
    assert Operation.SEARCH_PASSAGE in ops["zeeker-judgements.judgments"]
    assert Operation.SEARCH_PASSAGE not in ops["sglawwatch.commentaries"]
    assert Operation.PARENT_JOIN in ops["zeeker-judgements.judgments_fragments"]
    assert {k for k, o in ops.items() if Operation.URL_FETCH in o} == set(config.URL_COLUMNS)


def test_citing_cases_lookup_hint_is_query_table() -> None:
    c = CATALOG.collection("citing-cases")
    assert [lk.tool for lk in c.lookups] == ["query_table"]


def test_open_hansard_attribution_kept_verbatim() -> None:
    attribution = config.OPEN_HANSARD_ATTRIBUTION
    assert attribution in CATALOG.collection("hansard").purpose
    assert CATALOG.table("sg-parliament", "hansard_reports").attribution == attribution
    assert attribution in config.DATABASE_DESCRIPTIONS["sg-parliament"]


def test_summary_origins_are_never_guessed() -> None:
    known = {
        t.key: t.summary_origin
        for t in CATALOG.tables
        if t.summary_origin not in (SummaryOrigin.UNKNOWN, SummaryOrigin.NONE)
    }
    assert known == {
        # Confirmed by the maintainer on 27 December 2026: PDPC's own page text.
        "pdpc.guidance_by_topic": SummaryOrigin.PUBLISHER,
        "pdpc.regulatory_guidance": SummaryOrigin.PUBLISHER,
        "sg-parliament.hansard_reports": SummaryOrigin.ZEEKER_AI,
        "zeeker-judgements.citation_principles": SummaryOrigin.MODEL_EXTRACTION,
    }


def test_newsroom_license_is_flagged_conflicting_and_served_as_unconfirmed() -> None:
    """The declaration still records the configured index licence; EVID-1
    (revision 2026-12-23.1) serves the non-granting fallback instead, and
    only for databases whose licence metadata conflicts."""
    from mcp_zeeker.core.catalog import LicenseStatus

    d = CATALOG.database("sg-gov-newsrooms")
    assert d.license_status is LicenseStatus.CONFLICTING
    assert d.license == ("CC-BY-4.0", config.LICENSE_DEFAULT_URL)
    assert config.LICENSES["sg-gov-newsrooms"] == config.LICENSE_UNCONFIRMED
    assert config.LICENSE_UNCONFIRMED_DATABASES == {"sg-gov-newsrooms"}
    for other in CATALOG.databases:
        if other.name != "sg-gov-newsrooms":
            assert config.LICENSES[other.name] == other.license


# ---------------------------------------------------------------------------
# Hand-written maps: two-way consistency with the catalog
# ---------------------------------------------------------------------------


def test_hidden_tables_two_way_consistent_with_withheld() -> None:
    from mcp_zeeker.core.config_lookup import hidden_tables_for

    for db in config.ALLOWED_DATABASES:
        hidden = hidden_tables_for(db)
        withheld = {w.table for w in CATALOG.withheld_in(db)}
        observed = set(SNAPSHOT[db]["tables"])
        # Every config-hidden table observed upstream is withheld…
        assert (hidden & observed) <= withheld
        # …and every platform/operational withheld table is config-hidden.
        bookkeeping = {
            w.table
            for w in CATALOG.withheld_in(db)
            if "bookkeeping" in w.reason or "platform-internal" in w.reason
        }
        assert bookkeeping - {"unresolved_terms"} <= hidden
        # Nothing config-hidden is declared public.
        assert not hidden & {t.table for t in CATALOG.tables_in(db)}


def test_hidden_columns_name_declared_tables_only() -> None:
    from mcp_zeeker.core.config_lookup import hidden_columns_for as hcf

    for t in CATALOG.tables:
        assert not set(t.fields) & hcf(t.database, t.table), t.key


def test_column_descriptions_and_types_reference_declared_fields() -> None:
    for db, tables in config.COLUMN_DESCRIPTIONS.items():
        for table, cols in tables.items():
            decl = CATALOG.public_decl(db, table)
            assert decl is not None, f"{db}.{table}"
            assert set(cols) <= set(decl.fields), f"{db}.{table}"
    for key, cols in config.COLUMN_TYPES.items():
        decl = CATALOG.public_decl(*key.split(".", 1))
        assert decl is not None, key
        assert set(cols) <= set(decl.fields), key


# ---------------------------------------------------------------------------
# Row 02: an unreviewed direct route and a missing route fail identically
# ---------------------------------------------------------------------------


class SnapshotUpstream(FakeUpstream):
    """Serves the reviewed snapshot as the upstream schema."""

    def _route(self, request: httpx.Request) -> httpx.Response:
        parts = [p for p in request.url.path.split("/") if p]
        if (
            len(parts) == 1
            and parts[0].endswith(".json")
            and parts[0][:-5] in SNAPSHOT
            and "sql" not in request.url.params
        ):
            return httpx.Response(200, json=_snapshot_payload(parts[0][:-5]))
        return super()._route(request)


_WITHHELD_OBSERVED = sorted(
    (w.database, w.table) for w in CATALOG.withheld if w.table in SNAPSHOT[w.database]["tables"]
)


def _norm(text: str, name: str) -> str:
    return text.split(" [request_id:")[0].replace(name, "<T>")


@pytest.mark.parametrize(("db", "table"), _WITHHELD_OBSERVED)
async def test_withheld_route_and_missing_route_fail_byte_identically(
    db: str, table: str, monkeypatch
) -> None:
    from tests.test_catalog_publication import marker_env

    freeze_retrieved_at(monkeypatch)
    missing = "zz_missing_route"
    upstream = SnapshotUpstream()
    async with marker_env(upstream) as (client, _):
        listed = await client.call_tool("list_tables", {"database": db})
        for tool, extra in (
            ("describe_table", {}),
            ("query_table", {}),
            ("query_table", {"columns": ["id"]}),
            ("fetch", {"url": "https://example.invalid/x"}),
        ):
            a = await client.call_tool(
                tool, {"database": db, "table": table, **extra}, raise_on_error=False
            )
            b = await client.call_tool(
                tool, {"database": db, "table": missing, **extra}, raise_on_error=False
            )
            assert a.is_error and b.is_error
            assert _norm(a.content[0].text, table) == _norm(b.content[0].text, missing)
    assert table not in [r["name"] for r in listed.structured_content["data"]]
    # No row or schema request ever names the withheld table.
    assert not any(p.startswith(f"/{db}/{table}") for p in upstream.paths)


# ---------------------------------------------------------------------------
# Warmer: never touches undeclared or blocked targets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ranking", ["legacy", "bm25_rrf"])
async def test_warmer_never_targets_undeclared_or_blocked_tables(monkeypatch, ranking) -> None:
    from mcp_zeeker.core.fts_warmer import select_warm_targets

    monkeypatch.setattr(config, "SEARCH_RANKING", ranking)
    payload = copy.deepcopy(_snapshot_payload("sglawwatch"))
    # Unapproved column inside headlines' index → that channel is blocked.
    for t in payload["tables"]:
        if t["name"] == "headlines_fts":
            t["columns"].insert(0, "text")
    summary = DatabaseSummary.model_validate(payload)
    visible = set(public_surface("sglawwatch", summary))
    tables, fragments = await select_warm_targets("sglawwatch", summary, visible)
    names = {t[0] for t in tables} | {f.fragment_table for f in fragments}
    assert "headlines" not in names
    assert "commentaries_fragments" not in names  # withheld (pending review)
    assert {"commentaries", "about_singapore_law"} <= names
