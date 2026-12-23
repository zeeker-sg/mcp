"""EVID-1 — no uncitable evidence row on any table; passages cite their parent;
licence fallback; Hansard and principle provenance (acceptance rows 07, 08).

"Every evidence row carries a usable `_citation` with a source locator [...].
A passage must resolve to a parent citation and available pinpoint, even if
the parent lookup key was supplied as a filter. Omit missing pinpoints. If no
safe citation can be built, fail that search target or the affected retrieval
call explicitly. [...] Never silently drop evidence or emit a timestamp alone."

"Use a reviewed fallback when license metadata is unavailable. If terms
conflict or remain unknown, withhold disputed text and avoid claiming
permissive rights. Test both cold and warm metadata paths."

Real tools through the in-memory MCP client against the catalog upstream.
Committed fixtures only; no network.
"""

from __future__ import annotations

import httpx
import pytest

from mcp_zeeker import config
from mcp_zeeker.core.catalog import Operation
from mcp_zeeker.core.metadata_cache import MetadataCache
from tests.core.evidence_fusion_scenarios import snapshot_row
from tests.perf.catalog_upstream import RECORD, catalog_env
from tests.perf.harness import freeze_retrieved_at
from tests.tools.test_search_evidence import FilteringUpstream

pytestmark = pytest.mark.strict_fts_index

RANKINGS = ["legacy", "bm25", "bm25_rrf"]
UNAVAILABLE_SEARCH = "upstream_unavailable: all search targets failed"
UNAVAILABLE_CALL = "upstream_unavailable: upstream call failed"

# The reviewed source locator of every public non-fragment table — written
# out so the parametrisation does not depend on the code under test.
EXPECTED_LOCATORS: dict[tuple[str, str], str] = {
    ("zeeker-judgements", "judgments"): "source_url",
    ("zeeker-judgements", "citation_principles"): "source_url",
    ("pdpc", "enforcement_decisions"): "decision_url",
    ("pdpc", "guidance_by_topic"): "page_url",
    ("pdpc", "regulatory_guidance"): "page_url",
    **{
        ("sg-gov-newsrooms", t): "source_url"
        for t in (
            "acra_news",
            "agc_news",
            "ccs_news",
            "ipos_news",
            "judiciary_news",
            "mlaw_news",
            "mom_news",
            "pdpc_news",
        )
    },
    ("sglawwatch", "about_singapore_law"): "item_url",
    ("sglawwatch", "commentaries"): "link",
    ("sglawwatch", "headlines"): "source_link",
    ("sg-law-cookies", "cookies"): "source_url",
    ("sg-law-cookies", "judgment_issues"): "source_url",
    ("sg-law-cookies", "judgments"): "source_url",
    ("sg-parliament", "hansard_reports"): "source_url",
}
PUBLIC_RECORD_TABLES = sorted(EXPECTED_LOCATORS)
SEARCHABLE_TABLES = [
    (t.database, t.table)
    for t in config.CATALOG.tables
    if t.record_search is not None and t.operations
]
FETCHABLE_TABLES = [
    (t.database, t.table)
    for t in config.CATALOG.tables
    if Operation.URL_FETCH in t.operations and t.url_column is not None
]


@pytest.fixture(autouse=True)
def _frozen(monkeypatch) -> None:
    freeze_retrieved_at(monkeypatch)


@pytest.fixture(params=RANKINGS)
def ranking(request, monkeypatch) -> str:
    monkeypatch.setattr(config, "SEARCH_RANKING", request.param)
    return request.param


def _collection_of(db: str, table: str) -> str:
    return next(c.id for c in config.CATALOG.collections if c.database == db and table in c.tables)


def _uncitable_rows(db: str, table: str, blank: str | None = "") -> list[dict]:
    locator = EXPECTED_LOCATORS[(db, table)]
    return [snapshot_row(db, table, i, **{locator: blank}) for i in range(2)]


def _guard_removed(monkeypatch) -> None:
    """Mutation: the locator guard reports nothing missing."""
    import mcp_zeeker.core.search as core_search
    import mcp_zeeker.tools.retrieval as retrieval

    never = lambda *a, **k: False  # noqa: E731
    monkeypatch.setattr(core_search, "citation_locator_missing", never)
    monkeypatch.setattr(retrieval, "citation_locator_missing", never)


# ---------------------------------------------------------------------------
# The locator guard — every public table
# ---------------------------------------------------------------------------


def test_every_public_table_declares_a_locator_or_is_cited_through_its_parent() -> None:
    assert config.CITATION_LOCATOR_COLUMNS == EXPECTED_LOCATORS
    for t in config.CATALOG.tables:
        if not t.operations:
            continue
        if t.fragment_of is not None:
            assert (t.database, t.table) in config.FRAGMENT_PINPOINTS
        else:
            assert config.CITATION_LOCATOR_COLUMNS[(t.database, t.table)] == t.citation.locator
            assert "{" + t.citation.locator + "}" in t.citation.template
    assert config.CATALOG.problems() == []


@pytest.mark.parametrize("db_table", SEARCHABLE_TABLES, ids=lambda k: ".".join(k))
def test_search_preview_url_is_the_citation_locator(db_table) -> None:
    """The URL a search row shows (and the lookup filters on) is the same
    column the citation guard checks — for record rows and for the parent
    rows passage hits are reported as."""
    from mcp_zeeker.core.search import resolve_preview_columns

    db, table = db_table
    decl = config.CATALOG.table(db, table)
    preview = resolve_preview_columns(db, table, set(decl.fields))
    assert preview is not None
    assert preview["url"] == EXPECTED_LOCATORS[(db, table)]


@pytest.mark.parametrize("db_table", SEARCHABLE_TABLES, ids=lambda k: ".".join(k))
async def test_search_target_with_an_uncitable_row_fails_explicitly(ranking, db_table) -> None:
    db, table = db_table
    collection = _collection_of(db, table)
    up = FilteringUpstream(rows=1)
    up.set_rows(db, table, RECORD, _uncitable_rows(db, table))
    async with catalog_env(up) as env:
        result = await env.client.call_tool(
            "search",
            {"query": "retention", "collections": [collection]},
            raise_on_error=False,
        )
    if result.is_error:
        # Every other target of the collection also failed (or none exists).
        assert result.content[0].text == UNAVAILABLE_SEARCH
        return
    body = result.structured_content
    # No row of the failed record list is served (a passage target of the
    # same table may still serve its own, citable rows).
    assert not [r for r in body["data"] if r["table"] == table and not r["url"]]
    target = next(
        t
        for t in body["pagination"]["coverage"]["targets"]
        if t["table"] == table and t["channel"] == "record"
    )
    assert target["status"] == "failed" and target["reason"] == "uncitable_record"
    for row in body["data"]:
        assert row["url"] and row["url"] in row["_citation"]


@pytest.mark.parametrize("db_table", SEARCHABLE_TABLES, ids=lambda k: ".".join(k))
async def test_search_mutation_without_the_guard_serves_the_uncitable_row(
    monkeypatch, db_table
) -> None:
    db, table = db_table
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25")
    _guard_removed(monkeypatch)
    up = FilteringUpstream(rows=1)
    up.set_rows(db, table, RECORD, _uncitable_rows(db, table))
    async with catalog_env(up) as env:
        result = await env.client.call_tool(
            "search", {"query": "retention", "collections": [_collection_of(db, table)]}
        )
    assert [r for r in result.structured_content["data"] if r["table"] == table]


@pytest.mark.parametrize("blank", ["", "   ", None])
@pytest.mark.parametrize("db_table", PUBLIC_RECORD_TABLES, ids=lambda k: ".".join(k))
async def test_query_table_row_without_its_locator_fails_the_call(db_table, blank) -> None:
    db, table = db_table
    up = FilteringUpstream(rows=0)
    up.set_rows(db, table, RECORD, _uncitable_rows(db, table, blank))
    async with catalog_env(up) as env:
        result = await env.client.call_tool(
            "query_table", {"database": db, "table": table}, raise_on_error=False
        )
    assert result.is_error
    assert result.content[0].text == UNAVAILABLE_CALL


@pytest.mark.parametrize("db_table", PUBLIC_RECORD_TABLES, ids=lambda k: ".".join(k))
async def test_query_table_mutation_without_the_guard_emits_a_locatorless_citation(
    monkeypatch, db_table
) -> None:
    db, table = db_table
    _guard_removed(monkeypatch)
    up = FilteringUpstream(rows=0)
    up.set_rows(db, table, RECORD, _uncitable_rows(db, table))
    async with catalog_env(up) as env:
        result = await env.client.call_tool("query_table", {"database": db, "table": table})
    assert result.structured_content["data"]


@pytest.mark.parametrize("db_table", FETCHABLE_TABLES, ids=lambda k: ".".join(k))
async def test_fetch_row_without_its_locator_fails_the_call(monkeypatch, db_table) -> None:
    db, table = db_table
    up = FilteringUpstream(rows=0)
    url_col = config.URL_COLUMNS[f"{db}.{table}"]
    locator = EXPECTED_LOCATORS[(db, table)]
    url = "https://example.test/fetch/1"
    row = snapshot_row(db, table, 0, **{url_col: url})
    row[locator] = row[locator] if locator != url_col else url
    # The row fetch finds is uncitable when its locator is unusable. Where the
    # locator IS the fetch key the only way to get there is an upstream that
    # ignores the key, so play that. Review 2 (R03): fetch also refuses a row
    # whose stored URL is not the requested one, so the caller asks for the
    # very (unusable) value the row stores — only the locator guard stops it.
    bad = {**row, locator: "unavailable"}
    url = bad[url_col]
    up.set_rows(db, table, RECORD, [bad])
    monkeypatch.setattr(
        FilteringUpstream,
        "_respond",
        lambda self, seen, request: (
            httpx.Response(
                200,
                json={
                    "rows": [bad],
                    "next": None,
                    "truncated": False,
                    "filtered_table_rows_count": 1,
                },
            )
            if seen.kind == "other" and seen.table == table
            else super(FilteringUpstream, self)._respond(seen, request)
        ),
    )
    async with catalog_env(up) as env:
        result = await env.client.call_tool(
            "fetch", {"database": db, "table": table, "url": url}, raise_on_error=False
        )
        assert result.is_error and result.content[0].text == UNAVAILABLE_CALL
        _guard_removed(monkeypatch)
        mutated = await env.client.call_tool(
            "fetch", {"database": db, "table": table, "url": url}, raise_on_error=False
        )
    assert not mutated.is_error, "mutation: without the guard the uncitable row is served"


# ---------------------------------------------------------------------------
# Passages cite their parent and pinpoint
# ---------------------------------------------------------------------------

_FRAGMENTS = {
    ("zeeker-judgements", "judgments_fragments"): ("judgments", "source_url", "judgment_id"),
    ("pdpc", "enforcement_decisions_fragments"): (
        "enforcement_decisions",
        "decision_url",
        "parent_id",
    ),
    ("sglawwatch", "about_singapore_law_fragments"): (
        "about_singapore_law",
        "item_url",
        "item_id",
    ),
}
PARENT_URL = "https://example.test/parent/1"


def _fragment_upstream(db: str, table: str, pinpoints: list) -> FilteringUpstream:
    parent_table, url_col, fk = _FRAGMENTS[(db, table)]
    up = FilteringUpstream(rows=0)
    parent = snapshot_row(db, parent_table, 0, **{url_col: PARENT_URL, "id": "P1"})
    other = snapshot_row(db, parent_table, 1, id="P2")
    up.set_rows(db, parent_table, RECORD, [parent, other])
    frags = []
    for i, pin in enumerate(pinpoints):
        extra = {"paragraph_number": pin} if pin != "-" else {}
        frags.append(snapshot_row(db, table, i, **{fk: "P1", "id": f"P1_{i}", **extra}))
    frags.append(snapshot_row(db, table, 9, **{fk: "P2", "id": "P2_0"}))
    up.set_rows(db, table, RECORD, frags)
    return up


async def test_passage_cites_parent_locator_and_pinpoint_omitting_a_blank_one() -> None:
    db, table = "zeeker-judgements", "judgments_fragments"
    up = _fragment_upstream(db, table, [12, None, ""])
    async with catalog_env(up) as env:
        result = await env.client.call_tool(
            "query_table",
            {
                "database": db,
                "table": table,
                "filters": [{"column": "source_url", "op": "exact", "value": PARENT_URL}],
                # A narrow projection: the pinpoint is fetched internally.
                "columns": ["ordinal"],
            },
        )
    rows = result.structured_content["data"]
    assert [r["_citation"] for r in rows] == [
        f"{PARENT_URL} at [12]",
        PARENT_URL,
        PARENT_URL,
    ]
    for r in rows:
        assert set(r) == {"ordinal", "_citation"}
        assert "retrieved" not in r["_citation"]


async def test_passage_cites_the_parents_stored_url_not_the_callers_variant() -> None:
    """A URL variant that normalizes to an already-resolved parent reuses the
    cached join; the citation still carries the URL the parent table holds."""
    db, table = "zeeker-judgements", "judgments_fragments"
    up = _fragment_upstream(db, table, [7])
    variant = "HTTP://EXAMPLE.TEST/parent/1/"
    async with catalog_env(up) as env:
        for value in (PARENT_URL, variant):
            result = await env.client.call_tool(
                "query_table",
                {
                    "database": db,
                    "table": table,
                    "filters": [{"column": "source_url", "op": "exact", "value": value}],
                },
            )
            rows = result.structured_content["data"]
            assert rows and all(r["_citation"] == f"{PARENT_URL} at [7]" for r in rows)
        parent_lookups = [s for s in env.upstream.seen if s.table == "judgments"]
    assert len(parent_lookups) == 1, "the variant was served from the cached join"


@pytest.mark.parametrize(
    "db_table",
    [("pdpc", "enforcement_decisions_fragments"), ("sglawwatch", "about_singapore_law_fragments")],
    ids=lambda k: k[1],
)
async def test_passage_without_a_declared_pinpoint_cites_its_parent(db_table) -> None:
    db, table = db_table
    _, url_col, _ = _FRAGMENTS[db_table]
    up = _fragment_upstream(db, table, ["-"])
    async with catalog_env(up) as env:
        result = await env.client.call_tool(
            "query_table",
            {
                "database": db,
                "table": table,
                "filters": [{"column": url_col, "op": "exact", "value": PARENT_URL}],
            },
        )
    rows = result.structured_content["data"]
    assert rows and all(r["_citation"] == PARENT_URL for r in rows)


@pytest.mark.parametrize("db_table", sorted(_FRAGMENTS), ids=lambda k: k[1])
async def test_unknown_parent_returns_an_empty_page_not_the_whole_table(db_table) -> None:
    db, table = db_table
    _, url_col, _ = _FRAGMENTS[db_table]
    up = _fragment_upstream(db, table, ["-"])
    async with catalog_env(up) as env:
        result = await env.client.call_tool(
            "query_table",
            {
                "database": db,
                "table": table,
                "filters": [
                    {"column": url_col, "op": "exact", "value": "https://example.test/none"}
                ],
            },
        )
        seen_tables = {s.table for s in env.upstream.seen}
    assert result.structured_content["data"] == []
    assert table not in seen_tables


@pytest.mark.parametrize("db_table", sorted(_FRAGMENTS), ids=lambda k: k[1])
async def test_fragment_query_without_a_parent_filter_is_rejected(db_table) -> None:
    from mcp_zeeker.core.visibility import UNCITABLE_FRAGMENT_QUERY_MESSAGE

    db, table = db_table
    async with catalog_env(_fragment_upstream(db, table, ["-"])) as env:
        result = await env.client.call_tool(
            "query_table", {"database": db, "table": table}, raise_on_error=False
        )
        seen_tables = {s.table for s in env.upstream.seen}
    assert result.is_error
    assert result.content[0].text == UNCITABLE_FRAGMENT_QUERY_MESSAGE
    assert table not in seen_tables


# ---------------------------------------------------------------------------
# Licence fallback — conflicting terms never grant, cold or warm
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("upstream_claim", ["CC-BY-4.0", "All rights reserved", None])
async def test_conflicting_licence_is_the_fallback_cold_and_warm(upstream_claim) -> None:
    db_meta = {"license": upstream_claim} if upstream_claim else {}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"databases": {"sg-gov-newsrooms": db_meta}})

    async with httpx.AsyncClient(
        base_url=config.UPSTREAM_URL, transport=httpx.MockTransport(handler)
    ) as http:
        mc = MetadataCache(http, config.UPSTREAM_URL, ttl=60)
        cold = mc.license_for_sync("sg-gov-newsrooms")
        await mc.force_refresh()
        warm = mc.license_for_sync("sg-gov-newsrooms")
        awaited = await mc.license_for("sg-gov-newsrooms")
    assert cold == warm == awaited == config.LICENSE_UNCONFIRMED
    assert "no reuse rights are granted" in cold[0]
    assert cold[1] == ""


async def test_newsroom_responses_claim_no_permissive_rights_and_withhold_summaries(
    ranking,
) -> None:
    up = FilteringUpstream(rows=0)
    up.set_rows(
        "sg-gov-newsrooms",
        "mlaw_news",
        RECORD,
        [snapshot_row("sg-gov-newsrooms", "mlaw_news", i) for i in range(2)],
    )
    async with catalog_env(up) as env:
        found = await env.client.call_tool(
            "search", {"query": "retention", "collections": ["newsrooms"]}
        )
        listed = await env.client.call_tool(
            "query_table", {"database": "sg-gov-newsrooms", "table": "mlaw_news"}
        )
        # Review comment 3: the body is withheld on every route — asking for
        # it is asking for a column that does not exist.
        heavy = await env.client.call_tool(
            "query_table",
            {"database": "sg-gov-newsrooms", "table": "mlaw_news", "columns": ["content_text"]},
            raise_on_error=False,
        )
    fallback, url = config.LICENSE_UNCONFIRMED
    rows = found.structured_content["data"]
    assert rows
    for r in rows:
        assert r["license"] == fallback and not r["license_url"]
        assert r["summary"] is None and r["match_context"] is None
        assert r["text_policy"] == "process-only"
    assert listed.structured_content["provenance"]["license"] == fallback
    assert all("summary" not in r for r in listed.structured_content["data"])
    assert heavy.is_error
    assert heavy.content[0].text.startswith("unknown_column: Column not found")
    assert all("retrieved_content" not in r for r in listed.structured_content["data"])
    policy = config.CONTENT_POLICIES[("sg-gov-newsrooms", "mlaw_news")]
    assert policy["license"] == fallback and policy["redistribution"] == "process-only"
    for text in (found.content[0].text, listed.content[0].text, heavy.content[0].text):
        assert "CC-BY" not in text and "Open Data Licence" not in text
    # COMPAT-1: one representation of "no licence URL" on every surface, and
    # the one 3171d2f clients already accept (rows and provenance collapsed
    # "" to null; so did the minimal `_policy` fallback) — never "".
    assert all(r["license_url"] is None for r in rows)
    assert listed.structured_content["provenance"]["license_url"] is None


def test_only_conflicting_databases_use_the_fallback() -> None:
    from mcp_zeeker.core.catalog import LicenseStatus

    for d in config.CATALOG.databases:
        conflicting = d.license_status is LicenseStatus.CONFLICTING
        assert (d.name in config.LICENSE_UNCONFIRMED_DATABASES) == conflicting
        if conflicting:
            assert config.LICENSES[d.name] == config.LICENSE_UNCONFIRMED
            for (db, _t), policy in config.CONTENT_POLICIES.items():
                if db == d.name:
                    assert policy["redistribution"] != "allowed"
                    assert policy["license"] == config.LICENSE_UNCONFIRMED[0]


# ---------------------------------------------------------------------------
# Hansard (row 08) and principles: provenance kept apart
# ---------------------------------------------------------------------------


async def test_hansard_official_link_is_distinct_and_its_absence_is_reported() -> None:
    db, table = "sg-parliament", "hansard_reports"
    with_official = snapshot_row(
        db,
        table,
        0,
        source_url="https://example.test/openhansard/1",
        official_record_url="https://example.test/parliament/1",
    )
    without = snapshot_row(
        db, table, 1, source_url="https://example.test/openhansard/2", official_record_url=None
    )
    up = FilteringUpstream(rows=0)
    up.set_rows(db, table, RECORD, [with_official, without])
    async with catalog_env(up) as env:
        listed = await env.client.call_tool("query_table", {"database": db, "table": table})
        fetched = await env.client.call_tool(
            "fetch", {"database": db, "table": table, "url": "https://example.test/openhansard/2"}
        )
        heavy = await env.client.call_tool(
            "query_table", {"database": db, "table": table, "columns": ["content_text"]}
        )
    rows = listed.structured_content["data"]
    assert rows[0]["official_record_url"] == "https://example.test/parliament/1"
    assert rows[0]["source_url"] != rows[0]["official_record_url"]
    # A missing official link is reported (present, null) — never filled in
    # with the archive link.
    assert "official_record_url" in rows[1] and rows[1]["official_record_url"] is None
    assert fetched.structured_content["data"][0]["official_record_url"] is None
    # Cited to the archive page, never presented as the Official Report.
    for r in rows:
        assert r["_citation"].endswith(r["source_url"])
        assert "parliament/" not in r["_citation"]
    policy = heavy.structured_content["data"][0]["retrieved_content"]["_policy"]
    assert policy["source"] == config.OPEN_HANSARD_ATTRIBUTION
    assert policy["redistribution"] == "process-only"


async def test_requested_key_principle_keeps_source_and_caution() -> None:
    db, table = "zeeker-judgements", "citation_principles"
    up = FilteringUpstream(rows=0)
    up.set_rows(db, table, RECORD, [snapshot_row(db, table, 0)])
    async with catalog_env(up) as env:
        result = await env.client.call_tool(
            "query_table", {"database": db, "table": table, "columns": ["key_principle"]}
        )
    row = result.structured_content["data"][0]
    assert "key_principle" in row["retrieved_content"]
    assert {"source", "caution"} <= set(row)
