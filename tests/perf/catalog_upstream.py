"""Offline upstream that plays the WHOLE reviewed catalog (SRCH-1 / SRCH-2 / PERF-1).

`tests/perf/harness.py::FakeUpstream` replays captured fixtures, which cover
only part of the catalog and only the legacy table-view search. This upstream
serves every database of the reviewed schema snapshot
(`tests/fixtures/catalog/schema_snapshot.json`) and synthesizes search results
for BOTH dispatch paths:

* legacy   `GET /{db}/{table}.json?_search=...`   (record channel)
* ranked   `GET /{db}.json?sql=...`               (record and passage channels)

so the real `search` tool can be driven in every ranking mode, per target.

It records what was asked — database, public table and channel only, never
query text — and lets a test close an index, drop or hide a table, fail a
summary, or fail / delay / hang one target. No port is bound.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import httpx
from fastmcp import Client

import mcp_zeeker.app  # noqa: F401  (registers the tools on the shared FastMCP instance)
from mcp_zeeker import config
from mcp_zeeker.core.database_summary_cache import DatabaseSummaryCache
from mcp_zeeker.core.datasette_client import DatasetteClient
from mcp_zeeker.core.fragment_join import ParentPKCache
from mcp_zeeker.core.http_client import build_http_client
from mcp_zeeker.core.metadata_cache import MetadataCache
from mcp_zeeker.server import mcp

_SNAPSHOT_FILE = (
    Path(__file__).resolve().parent.parent / "fixtures" / "catalog" / "schema_snapshot.json"
)
SNAPSHOT: dict = json.loads(_SNAPSHOT_FILE.read_text())["databases"]

RECORD = "record"
PASSAGE = "passage"

# Marker placed in every synthesized upstream error body and (by tests) in
# index names: it must never reach a response, a coverage block or an error.
UPSTREAM_ERROR_MARKER = "UPSTREAM_BODY_MARKER_7f3a"

_RECORD_JOIN = re.compile(r'JOIN "([^"]+)" ON "[^"]+"\.rowid = _ranked\._rid')
_PASSAGE_JOIN = re.compile(r'JOIN "([^"]+)" p ON p\.')
_LIMIT = re.compile(r"LIMIT (\d+)\s*$")


def snapshot_payload(db: str) -> dict:
    """The names-only snapshot re-expanded into a Datasette `/{db}.json` payload
    (content tables plus their hidden FTS sidecars)."""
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


@dataclass(frozen=True)
class Seen:
    """One upstream request, reduced to what a test may assert on."""

    kind: str  # "summary" | "record" | "passage" | "metadata" | "other"
    database: str | None
    table: str | None  # the PUBLIC table (the parent for a passage)

    @property
    def target(self) -> tuple[str | None, str | None, str]:
        return (self.database, self.table, self.kind)


class CatalogUpstream:
    """MockTransport handler serving the reviewed snapshot + synthetic hits."""

    def __init__(self, *, rows: int = 2, latency_s: float = 0.0) -> None:
        self.schema: dict[str, dict] = {db: snapshot_payload(db) for db in SNAPSHOT}
        self.default_rows = rows
        self.latency_s = latency_s
        self.seen: list[Seen] = []
        self.in_flight = 0
        self.peak_in_flight = 0
        self.cancelled = 0
        self.completed = 0
        # (db, table, channel) -> (rows returned, total reported)
        self._hits: dict[tuple[str, str, str], tuple[int, int | None]] = {}
        # (db, table, channel) or ("summary", db) -> failure mode
        self._fail: dict[tuple, int | str] = {}
        # per-target extra latency (seconds)
        self._slow: dict[tuple, float] = {}
        self._rows_override: dict[tuple[str, str, str], list[dict]] = {}
        self._unknown_total: set[tuple[str, str, str]] = set()
        self._truncated: set[tuple[str, str, str]] = set()
        # columns of synthetic tables that are not in the snapshot file
        self.extra_columns: dict[tuple[str, str], list[str]] = {}
        # set by tests that want to hold requests until they say go
        self.gate: asyncio.Event | None = None

    # -- test controls -----------------------------------------------------
    def reset_records(self) -> None:
        self.seen = []
        self.peak_in_flight = 0
        self.cancelled = 0
        self.completed = 0

    def _table(self, db: str, name: str) -> dict:
        return next(t for t in self.schema[db]["tables"] if t["name"] == name)

    def drop_index(self, db: str, table: str) -> None:
        """Remove a table's FTS index (and sidecar) from the summary."""
        fts = self._table(db, table)["fts_table"]
        self._table(db, table)["fts_table"] = None
        self.schema[db]["tables"] = [t for t in self.schema[db]["tables"] if t["name"] != fts]

    def rename_index(self, db: str, table: str, new_name: str) -> None:
        """Give a table's FTS index another (private) name."""
        old = self._table(db, table)["fts_table"]
        sidecar = self._table(db, old)
        sidecar["columns"] = [new_name if c == old else c for c in sidecar["columns"]]
        sidecar["name"] = sidecar["fts_table"] = new_name
        self._table(db, table)["fts_table"] = new_name

    def widen_index(self, db: str, table: str, column: str) -> None:
        """Put an undeclared column into a table's index (blocks the channel)."""
        self._table(db, self._table(db, table)["fts_table"])["columns"].insert(0, column)

    def drop_sidecar(self, db: str, table: str) -> None:
        """Keep the table's `fts_table` pointer but remove the index table
        itself from the summary (the index cannot be confirmed)."""
        fts = self._table(db, table)["fts_table"]
        self.schema[db]["tables"] = [t for t in self.schema[db]["tables"] if t["name"] != fts]

    def drop_table(self, db: str, table: str) -> None:
        fts = self._table(db, table)["fts_table"]
        self.schema[db]["tables"] = [
            t for t in self.schema[db]["tables"] if t["name"] not in (table, fts)
        ]

    def hide_table(self, db: str, table: str) -> None:
        self._table(db, table)["hidden"] = True

    def drop_column(self, db: str, table: str, column: str) -> None:
        t = self._table(db, table)
        t["columns"] = [c for c in t["columns"] if c != column]

    def set_hits(
        self,
        db: str,
        table: str,
        channel: str = RECORD,
        *,
        rows: int,
        total: int | None = None,
        unknown_total: bool = False,
        truncated: bool = False,
    ) -> None:
        """Serve `rows` synthetic rows and report `total` matches (default:
        `rows`). `unknown_total` reports no count at all (Datasette's own
        count timed out); `truncated` marks the response as capped."""
        self._hits[(db, table, channel)] = (rows, total)
        self._unknown_total.discard((db, table, channel))
        self._truncated.discard((db, table, channel))
        if unknown_total:
            self._unknown_total.add((db, table, channel))
        if truncated:
            self._truncated.add((db, table, channel))

    def set_rows(self, db: str, table: str, channel: str, rows: list[dict]) -> None:
        """Serve these exact raw rows for one target."""
        self._rows_override[(db, table, channel)] = rows

    def fail(self, db: str, table: str, channel: str = RECORD, mode: int | str = 500) -> None:
        """mode: an HTTP status, "timeout", "sql_interrupted" or "hang"."""
        self._fail[(db, table, channel)] = mode

    def fail_summary(self, db: str, mode: int | str = 500) -> None:
        self._fail[("summary", db)] = mode

    def slow(self, db: str, table: str, channel: str, seconds: float) -> None:
        self._slow[(db, table, channel)] = seconds

    def slow_summary(self, db: str, seconds: float) -> None:
        """Delay the `/{db}.json` metadata read."""
        self._slow[(db, None, "summary")] = seconds

    def hang_summary(self, db: str) -> None:
        """The `/{db}.json` metadata read never answers."""
        self._fail[(db, None, "summary")] = "hang"

    # -- what was asked ----------------------------------------------------
    def dispatched(self) -> list[tuple[str | None, str | None, str]]:
        return [s.target for s in self.seen if s.kind in (RECORD, PASSAGE)]

    def summaries(self) -> list[str | None]:
        return [s.database for s in self.seen if s.kind == "summary"]

    def databases_contacted(self) -> set[str | None]:
        return {s.database for s in self.seen if s.database is not None}

    # -- synthesis ---------------------------------------------------------
    def _columns(self, db: str, table: str) -> list[str]:
        if (db, table) in self.extra_columns:
            return list(self.extra_columns[(db, table)])
        return list(SNAPSHOT[db]["tables"][table]["columns"])

    def _known(self, db: str | None, table: str | None) -> bool:
        return (db, table) in self.extra_columns or (
            db in SNAPSHOT and table in SNAPSHOT[db]["tables"]
        )

    def _raw_rows(self, db: str, table: str, channel: str, size: int) -> tuple[list[dict], int]:
        if (db, table, channel) in self._rows_override:
            rows = self._rows_override[(db, table, channel)][:size]
            return [dict(r) for r in rows], len(self._rows_override[(db, table, channel)])
        n, total = self._hits.get((db, table, channel), (self.default_rows, None))
        rows = []
        for i in range(min(n, size)):
            row: dict = {}
            for c in self._columns(db, table):
                if c.endswith("url") or c in ("link", "source_link", "permalink"):
                    row[c] = f"https://example.test/{db}/{table}/{i}"
                elif "date" in c:
                    row[c] = f"2026-01-{i + 1:02d}"
                else:
                    row[c] = f"{table} {c} {i}"
            rows.append(row)
        return rows, n if total is None else total

    def _classify(self, request: httpx.Request) -> Seen:
        path = request.url.path
        params = request.url.params
        parts = [p for p in path.split("/") if p]
        if path == "/-/metadata.json":
            return Seen("metadata", None, None)
        if len(parts) == 1 and parts[0].endswith(".json"):
            db = parts[0][:-5]
            sql = params.get("sql")
            if sql is None:
                return Seen("summary", db, None)
            m = _PASSAGE_JOIN.search(sql)
            if m:
                return Seen(PASSAGE, db, m.group(1))
            m = _RECORD_JOIN.search(sql)
            if m:
                return Seen(RECORD, db, m.group(1))
            return Seen("other", db, None)
        if len(parts) == 2 and parts[1].endswith(".json"):
            db, table = parts[0], parts[1][:-5]
            searching = any(k == "_search" or k.startswith("_search_") for k in params)
            return Seen(RECORD if searching else "other", db, table)
        return Seen("other", None, None)

    def _failure(self, mode: int | str, request: httpx.Request) -> httpx.Response:
        if mode == "timeout":
            raise httpx.ReadTimeout("fake upstream timeout", request=request)
        if mode == "sql_interrupted":
            return httpx.Response(400, json={"title": "SQL Interrupted"})
        return httpx.Response(int(mode), json={"ok": False, "error": UPSTREAM_ERROR_MARKER})

    def _respond(self, seen: Seen, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if seen.kind == "metadata":
            return httpx.Response(200, json={"databases": {}})
        if seen.kind == "summary":
            mode = self._fail.get(("summary", seen.database))
            if mode is not None:
                return self._failure(mode, request)
            if seen.database in self.schema:
                return httpx.Response(200, json=self.schema[seen.database])
            return httpx.Response(404, json={"ok": False})
        if seen.kind in (RECORD, PASSAGE):
            assert seen.database is not None and seen.table is not None
            key = (seen.database, seen.table, seen.kind)
            mode = self._fail.get(key)
            if mode is not None and mode != "hang":
                return self._failure(mode, request)
            sql = params.get("sql")
            if sql is None:
                size = int(params.get("_size", "100"))
                rows, total = self._raw_rows(seen.database, seen.table, seen.kind, size)
                wanted = params.get_list("_col")
                if wanted:
                    rows = [{c: r.get(c) for c in wanted} for r in rows]
                return httpx.Response(
                    200,
                    json={
                        "rows": rows,
                        "columns": wanted,
                        "next": None,
                        "truncated": key in self._truncated,
                        "filtered_table_rows_count": (
                            None if key in self._unknown_total else total
                        ),
                    },
                )
            m = _LIMIT.search(sql)
            size = int(m.group(1)) if m else 100
            rows, total = self._raw_rows(seen.database, seen.table, seen.kind, size)
            for i, r in enumerate(rows):
                r["_score"] = -float(len(rows) - i)
                r["_total"] = None if key in self._unknown_total else total
                r["_snippet"] = f"match context {i}"
            return httpx.Response(200, json={"rows": rows, "truncated": key in self._truncated})
        if seen.table == "_zeeker_schemas":
            return httpx.Response(
                200, json={"columns": ["resource_name", "column_definitions"], "rows": []}
            )
        if self._known(seen.database, seen.table):
            size = int(params.get("_size", "50"))
            rows, total = self._raw_rows(seen.database, seen.table, RECORD, size)
            return httpx.Response(
                200,
                json={
                    "rows": rows,
                    "next": None,
                    "truncated": False,
                    "filtered_table_rows_count": total,
                },
            )
        return httpx.Response(404, json={"ok": False})

    # -- transport handler -------------------------------------------------
    async def __call__(self, request: httpx.Request) -> httpx.Response:
        seen = self._classify(request)
        self.seen.append(seen)
        self.in_flight += 1
        self.peak_in_flight = max(self.peak_in_flight, self.in_flight)
        try:
            if self.gate is not None:
                await self.gate.wait()
            delay = self.latency_s + self._slow.get(seen.target, 0.0)
            if delay:
                await asyncio.sleep(delay)
            if self._fail.get(seen.target) == "hang":
                await asyncio.Event().wait()
            response = self._respond(seen, request)
            self.completed += 1
            return response
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        finally:
            self.in_flight -= 1


@dataclass
class CatalogEnv:
    upstream: CatalogUpstream
    client: Client
    http: httpx.AsyncClient

    @property
    def limiter(self):
        return self.http.upstream_limiter

    def expire_summaries(self) -> None:
        """Age every cached database summary past its TTL (warm → expired)."""
        cache = DatabaseSummaryCache.current()
        for db in list(cache._last_fetch):
            cache._last_fetch[db] -= cache._ttl + 1


@contextlib.asynccontextmanager
async def catalog_env(upstream: CatalogUpstream | None = None) -> AsyncIterator[CatalogEnv]:
    """Fresh caches + catalog upstream + in-memory MCP client, wired like the
    app lifespan (the production limited client, with the mock transport)."""
    upstream = upstream or CatalogUpstream()
    async with build_http_client(transport=httpx.MockTransport(upstream)) as http:
        mc_token = MetadataCache.bind(
            MetadataCache(http, config.UPSTREAM_URL, ttl=config.METADATA_TTL_SECONDS)
        )
        dc = DatasetteClient(http)
        dc_token = DatasetteClient.bind(dc)
        dsc_token = DatabaseSummaryCache.bind(
            DatabaseSummaryCache(dc, ttl=config.DATABASE_SUMMARY_TTL_SECONDS)
        )
        pk_token = ParentPKCache.bind(ParentPKCache())
        try:
            async with Client(mcp) as client:
                yield CatalogEnv(upstream=upstream, client=client, http=http)
        finally:
            await DatabaseSummaryCache.current().aclose()
            ParentPKCache.reset(pk_token)
            DatabaseSummaryCache.reset(dsc_token)
            DatasetteClient.reset(dc_token)
            MetadataCache.reset(mc_token)
            for cls in (MetadataCache, DatasetteClient, DatabaseSummaryCache, ParentPKCache):
                cls.clear_singleton()


def synthetic_catalog(
    base,
    *,
    collections: int,
    tables_per_collection: int,
    database: str = "sg-gov-newsrooms",
    prefix: str = "syn",
):
    """`base` plus `collections` unrelated synthetic searchable collections —
    the "10x unrelated catalog entries" of PERF-1 / acceptance row 12."""
    import dataclasses

    from mcp_zeeker.core.catalog import (
        CollectionDecl,
        RecordSearch,
        SourceType,
        SummaryOrigin,
        TableDecl,
    )

    cols = ("title", "summary", "source_url", "published_date")
    tables, colls = [], []
    for c in range(collections):
        names = tuple(f"{prefix}_{c}_{t}" for t in range(tables_per_collection))
        for name in names:
            tables.append(
                TableDecl(
                    database=database,
                    table=name,
                    description=f"synthetic table {name}",
                    source_type=SourceType.GOVERNMENT_ANNOUNCEMENT,
                    summary_origin=SummaryOrigin.UNKNOWN,
                    attribution="synthetic",
                    fields=cols,
                    light=cols,
                    url_column="source_url",
                    record_search=RecordSearch(fields=("title", "summary")),
                )
            )
        colls.append(
            CollectionDecl(
                id=f"{prefix}-{c}",
                label=f"Synthetic collection {c}",
                purpose="synthetic unrelated collection",
                source_type=SourceType.GOVERNMENT_ANNOUNCEMENT,
                database=database,
                tables=names,
                default_search=False,
            )
        )
    return dataclasses.replace(
        base, tables=(*base.tables, *tables), collections=(*base.collections, *colls)
    )


def add_synthetic_tables(upstream: CatalogUpstream, catalog, *, prefix: str = "syn") -> None:
    """Make the upstream schema carry the synthetic tables of `catalog` (with
    confined FTS sidecars), so unrelated catalog growth is real upstream too."""
    for decl in catalog.tables:
        if not decl.table.startswith(f"{prefix}_"):
            continue
        fts = f"{decl.table}_fts"
        upstream.extra_columns[(decl.database, decl.table)] = list(decl.fields)
        upstream.schema[decl.database]["tables"].extend(
            copy.deepcopy(
                [
                    {
                        "name": decl.table,
                        "hidden": False,
                        "count": 1,
                        "columns": list(decl.fields),
                        "primary_keys": [],
                        "fts_table": fts,
                    },
                    {
                        "name": fts,
                        "hidden": True,
                        "count": None,
                        "columns": [*decl.record_search.fields, fts, "rank"],
                        "primary_keys": [],
                        "fts_table": fts,
                    },
                ]
            )
        )
