"""
Content policy emission tests — Phase 6 Plan 06-03 GREEN body.

Parametrized per-(db, table) assertion that requesting a heavy column emits
`_policy` under `retrieved_content` with the exact 4-key shape from
`config.CONTENT_POLICIES`. Covers:

- D6-13: `_policy` is the per-(db, table) content-license posture key.
- D6-14: `_policy` lives ONLY inside `retrieved_content` — fetch (which
  strips HEAVY_COLUMNS) never emits `_policy`.
- D6-15: fallback path — when (db, table) is absent from CONTENT_POLICIES, a
  minimal `{source, license, license_url, redistribution}` policy is
  synthesized from the envelope license.

Parametrize source is `list(config.CONTENT_POLICIES.keys())` (CFG-02
auto-discovery — adding a new entry automatically gains test coverage). The
fallback path uses a monkeypatched copy of CONTENT_POLICIES with one entry
removed (the simplest way to make a real (db, table) "absent").
"""

from __future__ import annotations

import re

import httpx
import pytest

from mcp_zeeker import config
from mcp_zeeker.core.datasette_client import DatasetteClient
from mcp_zeeker.core.middleware.retrieved_at import RetrievedAtMiddleware

# ---------------------------------------------------------------------------
# Per-(db, table) heavy-column lookup — which heavy column to request via
# columns=[<heavy_col>] for each parametrized case. Sourced from
# RESEARCH §"Per-(db, table) Column Inventory" + LIGHT_COLUMNS / HEAVY_COLUMNS
# inspection.
#
# NOTE: pdpc.enforcement_decisions and the two PDPC guidance tables have NO
# heavy column — their `summary` is not in HEAVY_COLUMNS. They gained a content
# policy on 27 December 2026 (the maintainer's note that text lifted from the
# PDPC is government copyright), which shows as the `text_policy` label only:
# there is no `retrieved_content` to carry a `_policy` block. They are listed
# in `_NO_HEAVY_TEXT` and left out of the emission parametrization.
# ---------------------------------------------------------------------------

_HEAVY_COL_PER_TABLE: dict[tuple[str, str], str] = {
    ("zeeker-judgements", "judgments"): "content_text",
    ("zeeker-judgements", "judgments_fragments"): "content_text",
    ("zeeker-judgements", "citation_principles"): "key_principle",
    ("sg-parliament", "hansard_reports"): "content_text",
    ("pdpc", "enforcement_decisions_fragments"): "text",
    ("sglawwatch", "headlines"): "text",
    ("sglawwatch", "commentaries"): "full_text",
    ("sglawwatch", "about_singapore_law_fragments"): "content_text",
    ("sg-law-cookies", "cookies"): "why_it_matters",
    ("sg-law-cookies", "judgment_issues"): "holding",
}

_NO_HEAVY_TEXT: frozenset[tuple[str, str]] = frozenset(
    {
        ("pdpc", "enforcement_decisions"),
        ("pdpc", "guidance_by_topic"),
        ("pdpc", "regulatory_guidance"),
    }
)

# EVID-1 (review comment 3): the newsroom feeds keep their (non-granting)
# content policy, but their text is withheld on every route — there is no
# heavy column a caller can request, so no `retrieved_content` to carry the
# policy. Requesting the body is a request for a nonexistent column.
_TEXT_WITHHELD: dict[tuple[str, str], str] = {
    (t.database, t.table): "content_text" for t in config.CATALOG.tables if t.withheld_fields
}

# ---------------------------------------------------------------------------
# Fixtures (mirror the envelope_snapshot fixture set per Plan 06-03 action —
# duplication is cheaper than violating the single-plan-touch rule on
# tests/conftest.py).
# ---------------------------------------------------------------------------


@pytest.fixture
def passthrough_retrieved_at_middleware(monkeypatch, frozen_retrieved_at):
    """Bind the frozen instant via the production middleware seam.

    See tests/test_envelope_snapshot.py for the rationale (Open Question 3).
    The patched on_call_tool binds `tool_started_at` to the frozen datetime
    so the factories observe it via the contextvar accessor.
    """
    from mcp_zeeker.core.middleware.retrieved_at import tool_started_at

    async def _bind_frozen(self, context, call_next):  # noqa: ARG001
        token = tool_started_at.set(frozen_retrieved_at)
        try:
            return await call_next(context)
        finally:
            tool_started_at.reset(token)

    monkeypatch.setattr(RetrievedAtMiddleware, "on_call_tool", _bind_frozen)


@pytest.fixture
async def bound_datasette_client_for_policy(httpx_mock):
    """Bind a DatasetteClient for policy-emission tests.

    Does NOT pull in `stub_upstream` — each parametrized test stubs its OWN
    /{db}.json response shape so the upstream payload exposes only the table
    being tested. This avoids `stub_upstream`'s pre-registered tables polluting
    `_visible_tables` for tables that aren't in the per-test stub.
    """
    async with httpx.AsyncClient(base_url=config.UPSTREAM_URL) as http:
        dc = DatasetteClient(http)
        token = DatasetteClient.bind(dc)
        yield dc
        DatasetteClient.reset(token)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _db_url(name: str) -> str:
    base = config.UPSTREAM_URL.rstrip("/")
    return f"{base}/{name}.json"


def _table_url_re(database: str, table: str) -> re.Pattern[str]:
    base = re.escape(config.UPSTREAM_URL.rstrip("/"))
    return re.compile(rf"^{base}/{re.escape(database)}/{re.escape(table)}\.json(\?.*)?$")


def _zeeker_schemas_url(database: str) -> str:
    base = config.UPSTREAM_URL.rstrip("/")
    return f"{base}/{database}/_zeeker_schemas.json"


def _zeeker_schemas_payload() -> dict:
    return {
        "columns": [
            "resource_name",
            "schema_version",
            "schema_hash",
            "column_definitions",
            "created_at",
            "updated_at",
        ],
        "rows": [],
    }


def _db_payload_with_table(table: str, columns: list[str]) -> dict:
    """Build a minimal Datasette /{db}.json exposing one visible table."""
    return {
        "tables": [
            {
                "name": table,
                "hidden": False,
                "count": 10,
                "columns": columns,
                "primary_keys": [],
                "fts_table": None,
            }
        ]
    }


def _table_rows_payload(columns: list[str], row: dict) -> dict:
    return {
        "rows": [row],
        "columns": columns,
        "next": None,
        "truncated": False,
        "filtered_table_rows_count": 1,
    }


def _columns_for(database: str, table: str, heavy_col: str) -> list[str]:
    """Return the union of LIGHT_COLUMNS[(db, table)] + heavy_col."""
    light = list(config.LIGHT_COLUMNS.get(f"{database}.{table}", []))
    if heavy_col not in light:
        light.append(heavy_col)
    return light


_PARENT_URL = "https://example.test/parent/1"


def _fragment_parent_filters(database: str, table: str) -> list[dict] | None:
    """EVID-1: a fragment table is queryable only through its parent's URL
    (exact filter); None for any other table."""
    meta = config.FRAGMENT_PARENTS.get(f"{database}.{table}")
    if meta is None:
        return None
    url_col = config.URL_COLUMNS[f"{database}.{meta['parent_table']}"]
    return [{"column": url_col, "op": "exact", "value": _PARENT_URL}]


def _stub_table_for_policy_test(
    httpx_mock,
    database: str,
    table: str,
    heavy_col: str,
) -> None:
    """Pre-register the upstream stubs required for one (db, table) policy test."""
    cols = _columns_for(database, table, heavy_col)
    db_payload = _db_payload_with_table(table, cols)
    meta = config.FRAGMENT_PARENTS.get(f"{database}.{table}")
    if meta is not None:
        # EVID-1: fragment rows are cited through the parent — stub the
        # parent table (its URL column public) and the parent lookup.
        parent = meta["parent_table"]
        url_col = config.URL_COLUMNS[f"{database}.{parent}"]
        parent_cols = sorted(
            {*config.LIGHT_COLUMNS.get(f"{database}.{parent}", []), url_col}
            | {meta["parent_pk"], meta["parent_match_order_by"]}
        )
        db_payload["tables"].append(
            {
                "name": parent,
                "hidden": False,
                "count": 1,
                "columns": parent_cols,
                "primary_keys": [meta["parent_pk"]],
                "fts_table": None,
            }
        )
        db_payload["tables"][0]["columns"] = [*cols, meta["parent_fk"]]
        httpx_mock.add_response(
            url=_table_url_re(database, parent),
            json=_table_rows_payload(
                parent_cols,
                {
                    **{c: "fixture" for c in parent_cols},
                    meta["parent_pk"]: "p1",
                    # The parent's stored URL is its source locator (EVID-1).
                    url_col: _PARENT_URL,
                },
            ),
            is_reusable=True,
        )
    httpx_mock.add_response(
        url=_db_url(database),
        json=db_payload,
        is_reusable=True,
    )
    httpx_mock.add_response(
        url=_zeeker_schemas_url(database),
        json=_zeeker_schemas_payload(),
        is_reusable=True,
    )
    # Build a row containing every column the table exposes — so that downstream
    # citation synthesis (which is also exercised end-to-end here) has the
    # template's column-name fields available.
    row = {c: "fixture" for c in cols}
    row[heavy_col] = "heavy fixture body"
    # EVID-1: a record row is citable only with a usable source locator.
    locator = config.CITATION_LOCATOR_COLUMNS.get((database, table))
    if locator is not None:
        row[locator] = "https://example.test/record/1"
    httpx_mock.add_response(
        url=_table_url_re(database, table),
        json=_table_rows_payload(cols, row),
        is_reusable=True,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_tables_left_out_of_emission_really_have_no_heavy_text() -> None:
    """A policy with no heavy column beside it is a label only. If one of
    these tables ever declares a heavy field, it must join the emission test."""
    for database, table in sorted(_NO_HEAVY_TEXT):
        decl = config.CATALOG.table(database, table)
        assert (database, table) in config.CONTENT_POLICIES
        assert not set(decl.fields) & config.HEAVY_COLUMNS


@pytest.mark.parametrize(
    "db_table",
    sorted(set(config.CONTENT_POLICIES.keys()) - _NO_HEAVY_TEXT),
    ids=lambda dt: f"{dt[0]}.{dt[1]}",
)
async def test_policy_emitted_for_each_content_policy_entry(
    db_table: tuple[str, str],
    mcp_client,
    bound_datasette_client_for_policy,
    bound_metadata_cache,
    bound_parent_pk_cache,
    httpx_mock,
    frozen_retrieved_at,
    passthrough_retrieved_at_middleware,
) -> None:
    """D6-13 / D6-15: per-(db, table) `_policy` matches CONTENT_POLICIES verbatim.

    For each (db, table) in CONTENT_POLICIES (14 entries per Plan 06-01),
    stub an upstream response and invoke `query_table(database=db, table=t,
    columns=[<heavy_col>])`. Assert `data[0]["retrieved_content"]["_policy"]`
    equals `config.CONTENT_POLICIES[(db, table)]` byte-identical via dict
    equality (all 4 keys: source, license, license_url, redistribution).
    """
    db, table = db_table
    heavy_col = _HEAVY_COL_PER_TABLE.get(db_table)
    if heavy_col is None and db_table not in _TEXT_WITHHELD:  # defensive
        pytest.skip(f"no heavy column mapping for {db_table}")

    # Warm the metadata cache so the conftest's /-/metadata.json mock is
    # consumed (license_for_sync inside the handler doesn't trigger a fetch).
    await bound_metadata_cache.force_refresh()
    if db_table in _TEXT_WITHHELD:
        # Only the database summary is stubbed (the body column present
        # upstream): the request is refused before the table is read.
        withheld_col = _TEXT_WITHHELD[db_table]
        httpx_mock.add_response(
            url=_db_url(db),
            json=_db_payload_with_table(table, _columns_for(db, table, withheld_col)),
            is_reusable=True,
        )
        refused = await mcp_client.call_tool(
            "query_table",
            {"database": db, "table": table, "columns": [withheld_col]},
            raise_on_error=False,
        )
        assert refused.is_error
        assert refused.content[0].text.startswith("unknown_column: Column not found")
        assert config.CONTENT_POLICIES[db_table]["redistribution"] != "allowed"
        return
    _stub_table_for_policy_test(httpx_mock, db, table, heavy_col)

    args: dict = {"database": db, "table": table, "columns": [heavy_col]}
    parent_filters = _fragment_parent_filters(db, table)
    if parent_filters is not None:
        args["filters"] = parent_filters
    result = await mcp_client.call_tool("query_table", args)
    assert not result.is_error, f"{db_table}: query_table error: {result.content}"
    envelope = result.structured_content
    assert envelope["data"], f"{db_table}: expected at least one row"
    rc = envelope["data"][0].get("retrieved_content")
    assert rc is not None, f"{db_table}: expected retrieved_content (heavy projection)"
    policy = rc.get("_policy")
    assert policy is not None, f"{db_table}: expected _policy inside retrieved_content"
    assert policy == config.CONTENT_POLICIES[db_table], (
        f"{db_table}: _policy mismatch.\n"
        f"  expected: {config.CONTENT_POLICIES[db_table]!r}\n"
        f"  got:      {policy!r}"
    )


async def test_policy_fallback_when_table_missing_from_content_policies(
    monkeypatch,
    mcp_client,
    bound_datasette_client_for_policy,
    bound_metadata_cache,
    httpx_mock,
    frozen_retrieved_at,
    passthrough_retrieved_at_middleware,
) -> None:
    """D6-15: minimal `_policy` synthesized when (db, table) absent from config.

    Remove `("zeeker-judgements", "judgments")` from CONTENT_POLICIES via
    monkeypatch, then invoke query_table with a heavy projection. The handler
    falls through to the D6-15 fallback path which synthesizes the policy
    from the envelope license.

    Cold-cache (no upstream license metadata served) yields ("CC-BY-4.0",
    LICENSE_DEFAULT_URL) per D6-04 config fallback.
    """
    db, table = "zeeker-judgements", "judgments"
    heavy_col = "content_text"

    # Warm the metadata cache.
    await bound_metadata_cache.force_refresh()

    # Build a new CONTENT_POLICIES dict missing the target key.
    patched = {k: v for k, v in config.CONTENT_POLICIES.items() if k != (db, table)}
    monkeypatch.setattr("mcp_zeeker.config.CONTENT_POLICIES", patched)
    # Also patch the import-site copy in tools/retrieval.py — that module
    # reads config.CONTENT_POLICIES at call-time (not at import time), so the
    # monkeypatch on the module attribute is sufficient.

    _stub_table_for_policy_test(httpx_mock, db, table, heavy_col)

    result = await mcp_client.call_tool(
        "query_table",
        {"database": db, "table": table, "columns": [heavy_col]},
    )
    assert not result.is_error, f"query_table error: {result.content}"
    envelope = result.structured_content
    rc = envelope["data"][0].get("retrieved_content")
    assert rc is not None
    policy = rc.get("_policy")
    assert policy is not None, "fallback _policy missing"
    # D6-15 fallback shape — minimal 4 keys with envelope-license values.
    expected = {
        "source": db,
        "license": "CC-BY-4.0",
        "license_url": config.LICENSE_DEFAULT_URL,
        "redistribution": "allowed",
    }
    assert policy == expected, (
        f"fallback _policy mismatch.\n  expected: {expected}\n  got: {policy}"
    )


async def test_policy_never_present_on_fetch_path(
    mcp_client,
    bound_datasette_client_for_policy,
    bound_metadata_cache,
    httpx_mock,
    frozen_retrieved_at,
    passthrough_retrieved_at_middleware,
) -> None:
    """D6-14: fetch path never emits `_policy` (it strips HEAVY_COLUMNS).

    `fetch` excludes HEAVY_COLUMNS at column-projection time so the returned
    row has no `retrieved_content` key at all — hence no `_policy` either.
    """
    db, table = "zeeker-judgements", "judgments"
    heavy_col = "content_text"
    # Warm the metadata cache.
    await bound_metadata_cache.force_refresh()
    # Stub /{db}.json with judgments visible.
    cols = _columns_for(db, table, heavy_col)
    httpx_mock.add_response(
        url=_db_url(db),
        json=_db_payload_with_table(table, cols),
        is_reusable=True,
    )
    # Row carries the URL so fetch's __exact match succeeds.
    target_url = "https://www.elitigation.sg/gd/s/2026_SGDC_999"
    row = {c: "fixture" for c in cols}
    row["source_url"] = target_url
    row["content_text"] = "heavy body (must NOT surface via fetch)"
    httpx_mock.add_response(
        url=_table_url_re(db, table),
        json=_table_rows_payload(cols, row),
        is_reusable=True,
    )

    result = await mcp_client.call_tool(
        "fetch",
        {"database": db, "table": table, "url": target_url},
    )
    assert not result.is_error, f"fetch error: {result.content}"
    envelope = result.structured_content
    assert envelope["data"], "expected a single fetched row"
    row_out = envelope["data"][0]
    # D6-14: no retrieved_content on fetch.
    assert "retrieved_content" not in row_out, "fetch must not emit retrieved_content"
    # And no _policy at any level.
    assert "_policy" not in row_out, "fetch must not emit _policy at top level"
