"""CAT-2 / acceptance-matrix row 03: the collection directory (`view="collections"`).

Offline. The directory is read from the reviewed catalog with ZERO Datasette
requests; the legacy inventory (`view="databases"`) keeps its live, all-or-error
contract.
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest
import structlog
from fastmcp import Client

from mcp_zeeker import config
from mcp_zeeker.core.directory import VIEW_COLLECTIONS
from mcp_zeeker.server import mcp
from mcp_zeeker.tools.discovery import list_databases
from mcp_zeeker.tools.discovery_models import CollectionRow
from tests._corpus.hostile_inputs import CANARY_STRINGS
from tests._synthetic_catalog import bump_revision, install, synthetic_catalog
from tests.perf.harness import legacy_env

NINE_IDS = [
    "judgments",
    "citing-cases",
    "case-notes",
    "commentary",
    "headlines",
    "enforcement",
    "guidance",
    "newsrooms",
    "hansard",
]


async def _call(client, **args):
    return await client.call_tool("list_databases", args, raise_on_error=False)


def _text(result) -> str:
    return " ".join(getattr(c, "text", "") or "" for c in result.content)


def _ids(result) -> list[str]:
    return [r["id"] for r in result.structured_content["data"]]


def _cursor(result):
    return result.structured_content["pagination"]["next_cursor"]


@pytest.fixture
def no_upstream_clients(monkeypatch):
    """Any attempt to reach a Datasette client or cache fails the test."""
    from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache
    from mcp_zeeker.core.datasette_client import DatasetteClient
    from mcp_zeeker.core.metadata_cache import MetadataCache

    def boom(*a, **k):
        raise AssertionError("directory view touched an upstream client or cache")

    for cls in (DatasetteClient, DatabaseSummaryCache, MetadataCache):
        monkeypatch.setattr(cls, "current", boom)
    # UpstreamClassMiddleware only READS the client object's limiter for its
    # contention event (it never sends a request); it is exempted from the tripwire
    # so the handler path itself is what is checked.
    from mcp_zeeker.core.middleware import upstream_class

    monkeypatch.setattr(upstream_class, "_current_limiter", lambda: None)


# ---------------------------------------------------------------- row 03 core


async def test_directory_works_with_upstream_blocked(monkeypatch):
    """Row 03: block Datasette — the directory still works, legacy inventory reports unavailable."""
    async with legacy_env() as env:

        def _down(request):
            raise httpx.ConnectError("blocked", request=request)

        monkeypatch.setattr(env.upstream, "_route", _down)
        directory = await _call(env.client, view="collections")
        assert not directory.is_error
        assert _ids(directory) == sorted(NINE_IDS)
        assert env.upstream.paths == []  # zero requests for the directory
        legacy = await env.client.call_tool("list_databases", {}, raise_on_error=False)
        assert legacy.is_error
        assert "upstream_unavailable" in _text(legacy)
        # Only the legacy call reached the (blocked) upstream.
        assert len(env.upstream.paths) == len(config.ALLOWED_DATABASES)  # legacy only


async def test_directory_makes_zero_upstream_requests_when_healthy(no_upstream_clients):
    async with legacy_env() as env:
        env.upstream.reset_records()
        for args in (
            {"view": "collections"},
            {"view": "collections", "q": "second reading"},
            {"view": "collections", "limit": 2},
        ):
            assert not (await _call(env.client, **args)).is_error
        assert env.upstream.paths == []


async def test_directory_needs_no_bound_clients(no_upstream_clients):
    """No lifespan, no DatasetteClient, no caches: the directory is catalog-only."""
    async with Client(mcp) as client:
        result = await _call(client, view="collections")
    assert not result.is_error
    assert len(result.structured_content["data"]) == 9


async def test_directory_filter_second_reading_and_page_through_90(
    monkeypatch, no_upstream_clients
):
    """Row 03 verbatim: filter "second reading", page 90 synthetic entries, change the
    revision, verify invalid_cursor. No duplicates or gaps."""
    async with Client(mcp) as client:
        # Real catalog: "second reading" is a hansard alias.
        hit = await _call(client, view="collections", q="second reading")
        assert _ids(hit) == ["hansard"]

        install(monkeypatch, synthetic_catalog(90))
        for limit in (1, 7, 10, 20):
            seen: list[str] = []
            cursor = None
            pages = 0
            while True:
                args = {"view": "collections", "limit": limit}
                if cursor:
                    args["cursor"] = cursor
                page = await _call(client, **args)
                assert not page.is_error, _text(page)
                seen += _ids(page)
                cursor = _cursor(page)
                pages += 1
                if cursor is None:
                    break
            assert seen == [f"c{n:03d}" for n in range(90)], f"limit={limit}"
            assert pages == -(-90 // limit)

        # Filtered walk: 30 entries carry the alias.
        seen, cursor = [], None
        while True:
            args = {"view": "collections", "q": " Second Reading ", "limit": 8}
            if cursor:
                args["cursor"] = cursor
            page = await _call(client, **args)
            seen += _ids(page)
            cursor = _cursor(page)
            if cursor is None:
                break
        assert seen == [f"c{n:03d}" for n in range(0, 90, 3)]

        # Change the revision mid-walk -> invalid_cursor.
        first = await _call(client, view="collections", limit=10)
        cursor = _cursor(first)
        bump_revision(monkeypatch, "syn.2")
        stale = await _call(client, view="collections", limit=10, cursor=cursor)
        assert stale.is_error and _text(stale).startswith("invalid_cursor")
        # A walk restarted on the new revision works.
        assert not (await _call(client, view="collections", limit=10)).is_error


async def test_cursor_bound_to_filter_limit_view_and_revision(monkeypatch, no_upstream_clients):
    install(monkeypatch, synthetic_catalog(90))
    async with Client(mcp) as client:
        first = await _call(client, view="collections", q="zebra", limit=5)
        cursor = _cursor(first)
        assert cursor
        ok = await _call(client, view="collections", q="ZEBRA ", limit=5, cursor=cursor)
        assert not ok.is_error  # q is normalised: case and surrounding space do not matter
        for args in (
            {"q": "reading", "limit": 5},  # other filter
            {"limit": 5},  # no filter
            {"q": "zebra", "limit": 6},  # other limit
        ):
            bad = await _call(client, view="collections", cursor=cursor, **args)
            assert bad.is_error and _text(bad).startswith("invalid_cursor"), args


async def test_garbage_tampered_and_foreign_cursors_are_invalid(no_upstream_clients):
    from mcp_zeeker.core.cursor import canonical_shape_str, encode_cursor

    foreign = encode_cursor(
        canonical_shape_str("zeeker-judgements", "judgments", None, [], None), "x"
    )
    async with Client(mcp) as client:
        good = _cursor(await _call(client, view="collections", limit=2))
        for bad in (
            "",
            "!!not-base64!!",
            "AAAA",
            "a" * 5000,
            foreign,
            good[:-2] + "zz",
            good + "A",
        ):
            result = await _call(client, view="collections", limit=2, cursor=bad)
            assert result.is_error, bad[:20]
            assert _text(result).startswith("invalid_cursor"), (bad[:20], _text(result))
            assert bad == "" or bad[:30] not in _text(result)


async def test_empty_match_is_an_empty_page(no_upstream_clients):
    async with Client(mcp) as client:
        result = await _call(client, view="collections", q="zzz-no-such-collection")
    assert not result.is_error
    assert result.structured_content["data"] == []
    assert result.structured_content["pagination"]["next_cursor"] is None
    assert result.structured_content["pagination"]["total"] == 0


# --------------------------------------------------------------- content


async def test_nine_collections_on_first_unfiltered_page(no_upstream_clients):
    async with Client(mcp) as client:
        result = await _call(client, view="collections")
    sc = result.structured_content
    assert _ids(result) == sorted(NINE_IDS)  # sorted by stable id
    assert sc["pagination"]["next_cursor"] is None
    assert sc["pagination"]["total"] == 9
    prov = sc["provenance"]
    assert prov["source"] == "data.zeeker.sg"
    assert prov["license"] == "mixed" and prov["license_url"] is None
    assert prov["database"] is None and prov["table"] is None
    assert "Zeeker" in prov["attribution"]
    assert prov["retrieved_at"]


async def test_rows_validate_and_match_the_catalog(no_upstream_clients):
    async with Client(mcp) as client:
        result = await _call(client, view="collections")
    for raw in result.structured_content["data"]:
        row = CollectionRow.model_validate(raw)
        decl = config.CATALOG.collection(row.id)
        assert row.label == decl.label and row.purpose == decl.purpose
        assert row.source_type == decl.source_type.value
        assert row.database == decl.database
        assert row.tables == list(decl.tables)
        assert row.in_default_search is decl.default_search
        assert row.aliases == list(decl.aliases)
        assert row.catalog_revision == config.CATALOG.revision
        assert row.availability == "unchecked" and row.basis == "declared"
        assert row.source_freshness == "unknown"
        assert row.evidence_date == config.CATALOG_EVIDENCE_DATE
        assert raw["_citation"] and decl.id in raw["_citation"]
        assert config.CATALOG.revision in raw["_citation"]
        assert raw["index_license"] and "license" not in raw
        for lk in decl.lookups:
            assert lk.note in raw["lookup_hints"][lk.tool]
        for limitation in decl.limitations:
            assert limitation in row.limitations
        assert json.dumps(raw)  # JSON-friendly


async def test_operations_and_channels_follow_the_declarations(monkeypatch, no_upstream_clients):
    # Ranked mode: every declared channel is enabled (legacy mode drops passage
    # channels — tests/test_directory_channels_mode.py).
    monkeypatch.setattr(config, "SEARCH_RANKING", "bm25_rrf")
    async with Client(mcp) as client:
        rows = {
            r["id"]: r for r in (await _call(client, view="collections")).structured_content["data"]
        }
    assert rows["citing-cases"]["operations"] == {"query_table": "all"}
    assert rows["citing-cases"]["search_channels"] == []
    assert any("not searchable" in s.lower() for s in rows["citing-cases"]["limitations"])
    assert rows["judgments"]["search_channels"] == ["record", "passage"]
    assert rows["judgments"]["operations"] == {
        "search": "all",
        "query_table": "all",
        "fetch": "all",
    }
    # Eight newsroom feeds share one operation set: stated once, not eight times.
    assert rows["newsrooms"]["operations"] == {
        "search": "all",
        "query_table": "all",
        "fetch": "all",
    }
    assert len(rows["newsrooms"]["tables"]) == 8
    # Per-table differences stay discoverable.
    assert rows["commentary"]["operations"]["fetch"] == "all"
    assert rows["commentary"]["search_channels"] == ["record", "passage"]
    # Record-only configurations advertise their limitation.
    for cid in ("case-notes", "headlines", "guidance", "newsrooms", "hansard"):
        assert rows[cid]["search_channels"] == ["record"], cid
        assert any("passage" in s.lower() for s in rows[cid]["limitations"]), cid
    # Guidance: no fetch, pending review stated honestly.
    assert "fetch" not in rows["guidance"]["operations"]
    assert any(
        "review" in s.lower() and "pending" in s.lower() for s in rows["guidance"]["limitations"]
    )
    assert not any("review" in s.lower() for s in rows["judgments"]["limitations"])


async def test_license_is_index_scope_and_conflict_is_surfaced(no_upstream_clients):
    async with Client(mcp) as client:
        rows = {
            r["id"]: r for r in (await _call(client, view="collections")).structured_content["data"]
        }
    news = rows["newsrooms"]
    assert news["index_license_status"] == "conflicting"
    assert any("conflict" in s.lower() for s in news["limitations"])
    # EVID-1: conflicting terms. The directory shows the same non-granting
    # licence that newsroom rows are served with, never the configured index
    # licence, and the feeds' reviewed text policy.
    assert news["index_license"] == config.LICENSES["sg-gov-newsrooms"][0]
    assert news["index_license"] == config.LICENSE_UNCONFIRMED[0]
    assert "CC-BY" not in news["index_license"]
    assert news["index_license_url"] is None
    assert news["text_policy"] == "process-only"
    assert rows["judgments"]["index_license"] == "CC-BY-4.0"
    assert rows["judgments"]["text_policy"] == "process-only"
    assert rows["hansard"]["index_license_url"] == "https://www.parliament.gov.sg/terms-of-use"


async def test_hansard_carries_open_hansard_attribution_verbatim(no_upstream_clients):
    async with Client(mcp) as client:
        rows = {
            r["id"]: r for r in (await _call(client, view="collections")).structured_content["data"]
        }
    assert config.OPEN_HANSARD_ATTRIBUTION in rows["hansard"]["attribution"]


def test_evidence_date_is_the_reviewed_schema_snapshot_capture_date():
    import pathlib

    snap = json.loads(
        (pathlib.Path(__file__).parent / "fixtures/catalog/schema_snapshot.json").read_text()
    )
    assert config.CATALOG_EVIDENCE_DATE == snap["captured_on"]


async def test_directory_is_small(no_upstream_clients):
    async with Client(mcp) as client:
        data = (await _call(client, view="collections")).structured_content["data"]
    size = len(json.dumps(data, separators=(",", ":"), ensure_ascii=False))
    assert size < 12000, size  # measured and reported in the PR; guard against bloat


# ------------------------------------------------------------------- q


@pytest.mark.parametrize(
    ("q", "expected"),
    [
        ("HANSARD", ["hansard"]),
        ("hAnSaRd", ["hansard"]),
        ("  hansard\t", ["hansard"]),
        ("second reading", ["hansard"]),
        ("citing-cases", ["citing-cases"]),
        ("PDPC guidance", ["guidance"]),  # alias
        ("Court judgments", ["judgments"]),  # label
        ("ministry", ["newsrooms"]),  # alias
    ],
)
async def test_q_matches_id_label_and_alias_case_insensitively(q, expected, no_upstream_clients):
    async with Client(mcp) as client:
        result = await _call(client, view="collections", q=q)
    assert _ids(result) == expected


async def test_q_is_literal_and_does_not_search_purpose(no_upstream_clients):
    async with Client(mcp) as client:
        for q in ("*", ".*", "^h", "hans*", "%", "_ansard", "hansard OR judgments", '"hansard"'):
            assert _ids(await _call(client, view="collections", q=q)) == [], q
        # "questions and answers" occurs only in hansard's purpose text.
        assert _ids(await _call(client, view="collections", q="questions and answers")) == []


@pytest.mark.parametrize("q", ["", "   ", "\t\n", "x" * 101, " " + "x" * 101 + " "])
async def test_q_length_rejected(q, no_upstream_clients):
    async with Client(mcp) as client:
        result = await _call(client, view="collections", q=q)
    assert result.is_error and _text(result).startswith("invalid_query")


async def test_q_exactly_100_after_trim_is_accepted(no_upstream_clients):
    async with Client(mcp) as client:
        result = await _call(client, view="collections", q="  " + "x" * 100 + "  ")
    assert not result.is_error and result.structured_content["data"] == []


# --------------------------------------------- option validation (no echo)


@pytest.mark.parametrize(
    "args",
    [
        {"view": "tables"},
        {"view": "Collections"},
        {"view": ""},
        {"view": "collections", "limit": 0},
        {"view": "collections", "limit": 21},
        {"view": "collections", "limit": -5},
        {"q": "hansard"},
        {"limit": 10},
        {"limit": 1},
        {"cursor": "abc"},
        {"view": "databases", "q": "hansard"},
        {"view": "databases", "limit": 10},
        {"view": "databases", "cursor": "abc"},
        # wrong types: a fixed literal, never the framework message that quotes the value
        {"view": 5},
        {"view": "collections", "q": ["SECRETvalue"]},
        {"view": "collections", "limit": "SECRETvalue"},
        {"view": "collections", "limit": 2.5},
        {"view": "databases", "q": 7},
    ],
)
async def test_invalid_options_are_invalid_query_with_zero_upstream_requests(args):
    async with legacy_env() as env:
        env.upstream.reset_records()
        result = await _call(env.client, **args)
        assert result.is_error
        assert _text(result).startswith("invalid_query"), _text(result)
        assert "SECRET" not in _text(result) and "input_value" not in _text(result)
        assert env.upstream.paths == []


@pytest.mark.parametrize("canary", [c for c in CANARY_STRINGS if "\udc80" not in c])
async def test_hostile_values_never_echo(canary, caplog, no_upstream_clients):
    caplog.set_level(logging.DEBUG)
    with structlog.testing.capture_logs() as logs:
        async with Client(mcp) as client:
            outcomes = [
                await _call(client, view="collections", q=canary),
                await _call(client, view="collections", cursor=canary),
                await _call(client, view=canary),
                await _call(client, view="databases", q=canary),
            ]
    surfaces = " ".join(_text(r) for r in outcomes) + caplog.text + json.dumps(logs, default=str)
    assert canary not in surfaces
    assert all(
        not r.is_error or _text(r).split(":")[0] in {"invalid_query", "invalid_cursor"}
        for r in outcomes
    )


@pytest.mark.parametrize("canary", CANARY_STRINGS)
async def test_hostile_values_direct_call_are_safe(canary, no_upstream_clients):
    from fastmcp.exceptions import ToolError

    for kwargs in ({"q": canary}, {"cursor": canary}, {"view": canary}):
        view = kwargs.pop("view", VIEW_COLLECTIONS)
        try:
            await list_databases(view=view, **kwargs)
        except ToolError as exc:
            assert canary not in str(exc)
            assert str(exc).split(":")[0] in {"invalid_query", "invalid_cursor"}


# ------------------------------------------------ legacy view + rate limit


async def test_legacy_view_default_and_explicit_are_identical():
    async with legacy_env() as env:
        a = await env.client.call_tool("list_databases", {}, raise_on_error=False)
        b = await env.client.call_tool(
            "list_databases", {"view": "databases"}, raise_on_error=False
        )
    assert a.structured_content["data"] == b.structured_content["data"]
    assert [set(r) for r in a.structured_content["data"]] == [
        {"name", "description", "table_count", "license", "license_url"}
    ] * len(config.ALLOWED_DATABASES)
    assert a.structured_content["pagination"] is None


async def test_input_schema_is_flat_optional_and_backward_compatible():
    async with Client(mcp) as client:
        tool = next(t for t in await client.list_tools() if t.name == "list_databases")
    schema = tool.input_schema if hasattr(tool, "input_schema") else tool.inputSchema
    assert schema["type"] == "object"
    assert set(schema["properties"]) == {"view", "q", "limit", "cursor"}
    assert not schema.get("required")
    assert schema["properties"]["view"]["default"] == "databases"
    assert tool.description.rstrip().endswith(config.TOOL_TRAILER.rstrip())


async def test_rate_limiter_still_covers_the_directory_view(asgi_client):
    """The limiter is ASGI-level and never reads the body: directory calls drain the
    same per-IP bucket as every other tool call (there is no catalog-only bypass)."""
    ip = "203.0.113.77"
    headers = {
        "x-forwarded-for": ip,
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
    }
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "list_databases", "arguments": {"view": "collections"}},
        }
    ).encode()
    for _ in range(config.RATE_BURST):
        try:
            resp = await asgi_client.post("/mcp/", headers=headers, content=body)
            assert resp.status_code != 429
        except Exception:
            pass  # MCP lifespan is not running under ASGITransport; the limiter already counted it
    resp = await asgi_client.post("/mcp/", headers=headers, content=body)
    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == "rate_limited"
