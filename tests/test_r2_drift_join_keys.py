"""R11 (second review) — the drift report sees every upstream column a
declared route needs at runtime, including internal join keys.

Invariant: if a single upstream change (a column removed, an FTS index
removed or narrowed, a table hidden or removed) closes or narrows anything
`public_surface` serves, `compute_drift` reports drift for that database.

Before the fix the passage join keys (`PassageSearch.key` / `.link`) and the
parent-join keys (`FragmentRoute.parent_pk` / `.parent_fk`) were read by the
runtime gate in `config_lookup.public_surface` but never by the drift check,
because they are internal identifiers outside the declared public fields:
removing `judgments.id` or `judgments_fragments.judgment_id` closed passage
search and the parent join while drift reported all clear.
"""

from __future__ import annotations

import copy
import json

import httpx
import pytest
from scripts.catalog_drift import main
from structlog.testing import capture_logs

from mcp_zeeker import config
from mcp_zeeker.core.catalog import Operation, compute_drift
from mcp_zeeker.core.config_lookup import hidden_columns_for, public_surface
from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache
from mcp_zeeker.core.datasette_client import DatabaseSummary, DatasetteClient
from tests.test_catalog import SNAPSHOT, _snapshot_payload


def _surface(db: str, tables: list) -> dict:
    """What the public may use: per table, its operations, columns and the
    confined indexes. Any narrowing of this is a runtime effect of drift."""
    summary = DatabaseSummary.model_validate({"tables": tables})
    return {
        name: (pt.operations, pt.columns, pt.record_index, pt.passage_index)
        for name, pt in public_surface(db, summary).items()
    }


def _narrowed(before: dict, after: dict) -> bool:
    for name, (ops, cols, ridx, pidx) in before.items():
        if name not in after:
            return True
        a_ops, a_cols, a_ridx, a_pidx = after[name]
        if not a_ops >= ops or not set(a_cols) >= set(cols):
            return True
        if (ridx is not None and a_ridx is None) or (pidx is not None and a_pidx is None):
            return True
    return False


def _drift(db: str, tables: list):
    return compute_drift(config.CATALOG, db, tables, hidden_columns_for)


def _mutations(payload: dict):
    """Every single upstream change of one table: each column removed, the
    FTS index removed, each FTS column removed, the table hidden, the table
    removed. Yields (label, mutated table list)."""
    tables = payload["tables"]
    for i, t in enumerate(tables):
        if t.get("hidden") and t["name"].endswith("_fts"):
            continue  # FTS sidecars: mutated through their content table below
        for c in t["columns"]:
            m = copy.deepcopy(tables)
            m[i]["columns"].remove(c)
            yield f"{t['name']} -column {c}", m
        fts = t.get("fts_table")
        if fts:
            m = copy.deepcopy(tables)
            m[i]["fts_table"] = None
            yield f"{t['name']} -fts", m
            j = next(k for k, s in enumerate(tables) if s["name"] == fts)
            for c in tables[j]["columns"]:
                if c in (fts, "rank"):
                    continue
                m = copy.deepcopy(tables)
                m[j]["columns"].remove(c)
                yield f"{t['name']} -fts column {c}", m
        m = copy.deepcopy(tables)
        m[i]["hidden"] = True
        yield f"{t['name']} hidden", m
        m = copy.deepcopy(tables)
        del m[i]
        yield f"{t['name']} removed", m


@pytest.mark.parametrize("db", config.ALLOWED_DATABASES)
def test_every_runtime_narrowing_is_reported_as_drift(db: str) -> None:
    """Invariant (class test): any single upstream change that closes or
    narrows a public table, column, operation or search index is drift.
    Covers every runtime gate in `public_surface` at once — record and
    passage channels, URL fetch, parent join, columns, hidden and missing
    tables — and any gate a later level adds."""
    clean = _snapshot_payload(db)
    assert not _drift(db, clean["tables"]), "the reviewed snapshot carries no drift"
    before = _surface(db, clean["tables"])
    silent = [
        label
        for label, tables in _mutations(clean)
        if _narrowed(before, _surface(db, tables)) and not _drift(db, tables)
    ]
    assert silent == [], f"runtime narrowed but drift reported all clear: {silent}"


def _passage_routes() -> list[tuple[str, str, str, str, str]]:
    """(db, parent, parent key, fragment table, fragment link) for every
    declared passage route — from the catalog, not hard-coded."""
    out = []
    for t in config.CATALOG.tables:
        if t.passage_search is not None and t.database in SNAPSHOT:
            ps = t.passage_search
            out.append((t.database, t.table, ps.key, ps.fragment_table, ps.link))
    assert out, "at least one passage route is declared"
    return out


_ROUTES = _passage_routes()
_IDS = [f"{r[0]}:{r[1]}" for r in _ROUTES]


def _without(payload: dict, *cols: tuple[str, str]) -> list:
    tables = copy.deepcopy(payload["tables"])
    for table, col in cols:
        hit = next(t for t in tables if t["name"] == table)
        assert col in hit["columns"], (table, col)
        hit["columns"].remove(col)
    return tables


def _hide(payload: dict, table: str) -> list:
    tables = copy.deepcopy(payload["tables"])
    next(t for t in tables if t["name"] == table)["hidden"] = True
    return tables


@pytest.mark.parametrize("route", _ROUTES, ids=_IDS)
def test_missing_parent_key_is_reported(route) -> None:
    """Invariant: the parent key a passage route and parent join depend on is
    checked. Missing column (not missing value): `<parent>.<key>` removed."""
    db, parent, key, frag, _link = route
    tables = _without(_snapshot_payload(db), (parent, key))
    surface = _surface(db, tables)
    assert Operation.SEARCH_PASSAGE not in surface[parent][0]
    assert Operation.PARENT_JOIN not in surface[frag][0]
    drift = _drift(db, tables)
    assert drift.missing_columns == (f"{parent}.{key}",)
    assert drift.missing_tables == () and drift.missing_indexes == ()


@pytest.mark.parametrize("route", _ROUTES, ids=_IDS)
def test_missing_fragment_link_is_reported(route) -> None:
    """Invariant: the fragment foreign key both routes depend on is checked."""
    db, parent, _key, frag, link = route
    tables = _without(_snapshot_payload(db), (frag, link))
    surface = _surface(db, tables)
    assert Operation.SEARCH_PASSAGE not in surface[parent][0]
    assert Operation.PARENT_JOIN not in surface[frag][0]
    drift = _drift(db, tables)
    # Reported once although two declarations (passage link, parent_fk) need it.
    assert drift.missing_columns == (f"{frag}.{link}",)


@pytest.mark.parametrize("route", _ROUTES, ids=_IDS)
def test_both_keys_missing_are_both_reported(route) -> None:
    db, parent, key, frag, link = route
    tables = _without(_snapshot_payload(db), (parent, key), (frag, link))
    drift = _drift(db, tables)
    assert drift.missing_columns == tuple(sorted((f"{parent}.{key}", f"{frag}.{link}")))


@pytest.mark.parametrize("route", _ROUTES, ids=_IDS)
def test_hidden_fragment_table_with_its_key_present(route) -> None:
    """Key present but its table hidden: reported as the unavailable table
    and channel it is, never as a missing key column."""
    db, parent, _key, frag, link = route
    drift = _drift(db, _hide(_snapshot_payload(db), frag))
    assert frag in drift.missing_tables
    assert f"{parent}:passage" in drift.missing_indexes
    assert f"{frag}.{link}" not in drift.missing_columns


@pytest.mark.parametrize("route", _ROUTES, ids=_IDS)
def test_hidden_parent_table_with_its_key_present(route) -> None:
    db, parent, key, _frag, _link = route
    drift = _drift(db, _hide(_snapshot_payload(db), parent))
    assert parent in drift.missing_tables
    assert f"{parent}.{key}" not in drift.missing_columns


def _parent_routes() -> list[tuple[str, str, str]]:
    return [
        (t.database, t.fragment_of.parent_table, t.fragment_of.parent_match_order_by)
        for t in config.CATALOG.tables
        if t.fragment_of is not None and t.database in SNAPSHOT
    ]


@pytest.mark.parametrize("route", _parent_routes(), ids=lambda r: f"{r[0]}:{r[1]}")
def test_missing_parent_match_sort_column_is_reported(route) -> None:
    """The parent join sorts its parent lookup by `parent_match_order_by`.
    No runtime gate closes the join when it is absent (the join call fails
    upstream instead), so the class test above cannot see it: checked here,
    and reported once even though it is also a declared parent field."""
    db, parent, column = route
    drift = _drift(db, _without(_snapshot_payload(db), (parent, column)))
    assert drift.missing_columns == (f"{parent}.{column}",)


@pytest.mark.parametrize("db", sorted({r[0] for r in _ROUTES}))
def test_all_clear_is_unchanged(db: str) -> None:
    drift = _drift(db, _snapshot_payload(db)["tables"])
    assert not drift and drift.items() == []


# -- what reaches public output: counts and a fingerprint only ---------------

_DB, _PARENT, _KEY, _FRAG, _LINK = next(r for r in _ROUTES if r[0] == "zeeker-judgements")


def _transport_without_link() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        db = request.url.path.strip("/").removesuffix(".json")
        payload = _snapshot_payload(db)
        if db == _DB:
            payload["tables"] = _without(payload, (_FRAG, _LINK))
        return httpx.Response(200, json=payload)

    return httpx.MockTransport(handler)


def _no_ci(monkeypatch) -> None:
    for var in ("GITHUB_ACTIONS", "CI"):
        monkeypatch.delenv(var, raising=False)


def test_script_default_output_counts_a_missing_key_without_naming_it(capsys, monkeypatch):
    _no_ci(monkeypatch)
    assert main([], transport=_transport_without_link()) == 1
    captured = capsys.readouterr()
    assert f"{_DB}: DRIFT (fingerprint " in captured.out
    assert "declared column or join key missing upstream: 1" in captured.out
    assert _LINK not in captured.out + captured.err


def test_script_show_names_lists_the_missing_key_locally(capsys, monkeypatch):
    _no_ci(monkeypatch)
    assert main(["--show-names"], transport=_transport_without_link()) == 1
    assert f"{_FRAG}.{_LINK}" in capsys.readouterr().out


@pytest.mark.parametrize("var", ["GITHUB_ACTIONS", "CI"])
def test_script_show_names_still_refused_in_ci(var, capsys, monkeypatch):
    _no_ci(monkeypatch)
    monkeypatch.setenv(var, "true")
    assert main(["--show-names"], transport=_transport_without_link()) == 1
    captured = capsys.readouterr()
    assert _LINK not in captured.out + captured.err
    assert "--show-names" in captured.err


async def test_runtime_drift_event_counts_a_missing_key_without_naming_it():
    payload = _snapshot_payload(_DB)
    payload["tables"] = _without(payload, (_FRAG, _LINK))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(
        base_url=config.UPSTREAM_URL, transport=httpx.MockTransport(handler)
    ) as http:
        cache = DatabaseSummaryCache(DatasetteClient(http), ttl=300)
        with capture_logs() as logs:
            await cache.force_refresh(_DB)
    events = [e for e in logs if e["event"] == "catalog_drift"]
    assert len(events) == 1
    assert events[0]["missing_columns"] == 1
    assert _LINK not in json.dumps(logs)


@pytest.mark.parametrize("route", _parent_routes(), ids=lambda r: f"{r[0]}:{r[1]}")
def test_a_parent_match_sort_column_that_is_not_a_field_is_still_checked(route) -> None:
    """Invariant (R11): the parent join's sort column is checked as a join key
    in its own right, not only because it happens to be a declared public
    field. With the column withheld (not a field, hidden instead), removing
    it upstream is still drift."""
    import dataclasses

    db, parent, column = route
    decl = config.CATALOG.table(db, parent)
    assert column in decl.fields, "the premise: today it is also a field"
    narrowed = dataclasses.replace(decl, fields=tuple(f for f in decl.fields if f != column))
    catalog = dataclasses.replace(
        config.CATALOG,
        tables=tuple(narrowed if t is decl else t for t in config.CATALOG.tables),
    )

    def hidden(database: str, table: str) -> set[str]:
        extra = {column} if (database, table) == (db, parent) else set()
        return hidden_columns_for(database, table) | extra

    assert not compute_drift(catalog, db, _snapshot_payload(db)["tables"], hidden)
    drift = compute_drift(catalog, db, _without(_snapshot_payload(db), (parent, column)), hidden)
    assert drift.missing_columns == (f"{parent}.{column}",)
