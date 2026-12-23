"""PUB-1 drift reporting: private, counts-only, rate-limited.

The runtime `catalog_drift` event fires from a successful DatabaseSummaryCache
refresh when a database's drift fingerprint changes. It carries counts and a
fingerprint, never a table/column/index name (undeclared names are unreviewed
upstream data and must not reach a log). Names are for operators only, via
scripts/catalog_drift.py.
"""

from __future__ import annotations

import copy
import json

import httpx
import pytest
from structlog.testing import capture_logs

from mcp_zeeker import config
from mcp_zeeker.core.catalog import compute_drift, normalize_snapshot
from mcp_zeeker.core.config_lookup import hidden_columns_for
from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache
from mcp_zeeker.core.datasette_client import DatasetteClient
from tests.perf.harness import FIXTURES, _load

_DB = "zeeker-judgements"


def _clean_payload() -> dict:
    """The captured fixture, brought level with the catalog (it predates the
    `principles_extracted_at` column) so it carries no drift at all."""
    payload = copy.deepcopy(_load(FIXTURES / "database_metadata" / f"{_DB}.json"))
    for t in payload["tables"]:
        if t["name"] == "judgments" and "principles_extracted_at" not in t["columns"]:
            t["columns"].append("principles_extracted_at")
    if not any(t["name"] == "citation_principles" for t in payload["tables"]):
        snap = json.loads((FIXTURES.parent / "catalog" / "schema_snapshot.json").read_text())
        cp = snap["databases"][_DB]["tables"]["citation_principles"]
        payload["tables"].append(
            {"name": "citation_principles", "hidden": False, "columns": cp["columns"]}
        )
    return payload


def _drifted_payload(marker: str) -> dict:
    payload = copy.deepcopy(_clean_payload())
    payload["tables"].append(
        {"name": f"zz_{marker}", "hidden": False, "columns": ["a"], "fts_table": None}
    )
    for t in payload["tables"]:
        if t["name"] == "judgments":
            t["columns"].append(f"col_{marker}")
    return payload


async def _refresh_with(payloads: list[dict]) -> list[dict]:
    """Run one cache refresh per payload; return captured log events."""
    queue = list(payloads)

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=queue.pop(0))

    async with httpx.AsyncClient(
        base_url=config.UPSTREAM_URL, transport=httpx.MockTransport(_handler)
    ) as http:
        cache = DatabaseSummaryCache(DatasetteClient(http), ttl=300)
        with capture_logs() as logs:
            for _ in payloads:
                await cache.force_refresh(_DB)
    return logs


def test_drift_field_tuple_is_locked() -> None:
    assert config.CATALOG_DRIFT_FIELDS == (
        "database",
        "catalog_revision",
        "undeclared_tables",
        "undeclared_columns",
        "unconfined_indexes",
        "missing_tables",
        "missing_columns",
        "missing_indexes",
        "drift_fingerprint",
    )


async def test_drift_event_has_exactly_the_declared_fields_and_no_names() -> None:
    logs = await _refresh_with([_drifted_payload("mrk_q9")])
    events = [e for e in logs if e["event"] == "catalog_drift"]
    assert len(events) == 1
    event = events[0]
    fields = set(event) - {"event", "log_level"}
    assert fields == set(config.CATALOG_DRIFT_FIELDS)
    assert event["undeclared_tables"] == 1
    assert event["undeclared_columns"] == 1
    assert event["catalog_revision"] == config.CATALOG_REVISION
    assert "mrk_q9" not in json.dumps(logs)


async def test_drift_event_is_rate_limited_to_fingerprint_changes() -> None:
    logs = await _refresh_with(
        [
            _drifted_payload("a1"),
            _drifted_payload("a1"),  # same drift → silent
            _drifted_payload("b2"),  # new drift → one event
            _clean_payload(),  # drift cleared → silent
            _drifted_payload("b2"),  # drift returns → one event
        ]
    )
    assert len([e for e in logs if e["event"] == "catalog_drift"]) == 3


async def test_no_drift_no_event() -> None:
    logs = await _refresh_with([_clean_payload()])
    assert [e for e in logs if e["event"] == "catalog_drift"] == []


def test_compute_drift_names_each_kind() -> None:
    payload = _drifted_payload("x")
    for t in payload["tables"]:
        if t["name"] == "judgments_fts":
            t["columns"].insert(0, "content_text")  # index column outside declared fields
    drift = compute_drift(config.CATALOG, _DB, payload["tables"], hidden_columns_for)
    assert drift.undeclared_tables == ("zz_x",)
    assert drift.undeclared_columns == ("judgments.col_x",)
    assert drift.unconfined_indexes == ("judgments:record",)
    assert bool(drift)


def _hide(payload: dict, table: str) -> dict:
    payload = copy.deepcopy(payload)
    hits = [t for t in payload["tables"] if t["name"] == table]
    assert hits, table
    for t in hits:
        t["hidden"] = True
    return payload


def test_compute_drift_reports_a_declared_table_hidden_upstream() -> None:
    """Review comment 14: flag-only change — `judgments.hidden` flips to true.
    Runtime access closes; the daily check must say so (unavailable)."""
    clean = compute_drift(config.CATALOG, _DB, _clean_payload()["tables"], hidden_columns_for)
    assert not clean
    payload = _hide(_clean_payload(), "judgments")
    drift = compute_drift(config.CATALOG, _DB, payload["tables"], hidden_columns_for)
    assert bool(drift)
    # Reported like a missing table (its channels close with it).
    assert drift.missing_tables == ("judgments",)
    assert drift.undeclared_tables == ()


def test_compute_drift_reports_a_hidden_passage_backing_table() -> None:
    """Review comment 14: flag-only change on the passage backing table."""
    payload = _hide(_clean_payload(), "judgments_fragments")
    drift = compute_drift(config.CATALOG, _DB, payload["tables"], hidden_columns_for)
    assert bool(drift)
    assert "judgments_fragments" in drift.missing_tables
    assert "judgments:passage" in drift.missing_indexes
    assert "judgments:record" not in drift.missing_indexes


async def test_hidden_table_drift_event_is_counts_only() -> None:
    logs = await _refresh_with([_hide(_clean_payload(), "judgments")])
    events = [e for e in logs if e["event"] == "catalog_drift"]
    assert len(events) == 1
    assert set(events[0]) - {"event", "log_level"} == set(config.CATALOG_DRIFT_FIELDS)
    assert events[0]["missing_tables"] >= 1
    assert "judgments" not in json.dumps(
        {k: v for k, v in events[0].items() if k not in ("database",)}
    )


def test_hidden_declared_table_stays_closed_at_runtime() -> None:
    """Only reporting changes: a hidden declared table is still not public."""
    from mcp_zeeker.core.config_lookup import public_surface
    from mcp_zeeker.core.datasette_client import DatabaseSummary

    payload = _hide(_clean_payload(), "judgments")
    summary = DatabaseSummary.model_validate(payload)
    assert "judgments" not in public_surface(_DB, summary)


@pytest.mark.parametrize("db", config.ALLOWED_DATABASES)
def test_normalize_snapshot_folds_fts_sidecars(db: str) -> None:
    snap = json.loads((FIXTURES.parent / "catalog" / "schema_snapshot.json").read_text())
    tables = snap["databases"][db]["tables"]
    assert not any(name.endswith(("_fts", "_fts_data", "_fts_idx")) for name in tables)
    # Round trip: normalizing a re-expanded snapshot is stable.
    assert normalize_snapshot(
        [
            {"name": n, **{k: v for k, v in t.items() if k != "fts_columns"}}
            for n, t in tables.items()
        ]
    ) == {n: {**t, "fts_columns": None} for n, t in tables.items()}


async def test_metadata_cache_is_not_a_visibility_gate(monkeypatch) -> None:
    """MetadataCache (descriptions/licenses) never opens access: a table that
    only /-/metadata.json mentions — or that metadata describes while the
    catalog does not declare it — is not listed."""
    from tests.perf.harness import FakeUpstream
    from tests.test_catalog_publication import marker_env

    class _Upstream(FakeUpstream):
        def _route(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/-/metadata.json":
                meta = _load(FIXTURES / "database_metadata/_global_metadata.json")
                meta = copy.deepcopy(meta)
                meta.setdefault("databases", {}).setdefault(_DB, {}).setdefault("tables", {})[
                    "zz_meta_only"
                ] = {"description": "described upstream"}
                return httpx.Response(200, json=meta)
            if request.url.path == f"/{_DB}.json":
                payload = _clean_payload()
                payload["tables"].append({"name": "zz_meta_only", "columns": ["a"]})
                return httpx.Response(200, json=payload)
            return super()._route(request)

    async with marker_env(_Upstream()) as (client, _):
        res = await client.call_tool("list_tables", {"database": _DB})
    names = [r["name"] for r in res.structured_content["data"]]
    assert "zz_meta_only" not in names


def test_compute_drift_reports_a_match_field_that_left_the_index() -> None:
    """EVID-1 (review comment 3): the newsroom record channel matches on
    `title` only. If upstream rebuilds an index without `title`, the channel
    closes at runtime (it would otherwise match nothing, or only withheld
    text); the daily check must report it as a missing index, not stay quiet
    because the remaining columns are still inside the declared fields."""
    payload = copy.deepcopy(_load(FIXTURES / "database_metadata" / "sg-gov-newsrooms.json"))
    clean = compute_drift(config.CATALOG, "sg-gov-newsrooms", payload["tables"], hidden_columns_for)
    assert not clean
    for t in payload["tables"]:
        if t["name"] == "mlaw_news_fts":
            t["columns"].remove("title")
    drift = compute_drift(config.CATALOG, "sg-gov-newsrooms", payload["tables"], hidden_columns_for)
    assert bool(drift)
    assert drift.missing_indexes == ("mlaw_news:record",)
    assert drift.unconfined_indexes == ()
