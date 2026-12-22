"""
DatabaseSummaryCache — per-DB /{db}.json TTL cache with single-flight refresh.

Implements #6c / #10: cross-request caching of `DatasetteClient.get_database()`
responses. The search discovery path (`core/search.py`) and the visibility
helpers (`core/visibility.py`) both call `get_database(db)` multiple times per
search request, and the same data is re-fetched across requests. This cache
eliminates those redundant upstream calls in steady state.

Design:
- ONE shared refresh per key (single-flight): concurrent misses for the same
  DB wait on the same refresh — still one upstream request (prevents a
  stampede on the 8-parallel-search burst pattern from #6).
- PERF-1: the refresh runs in its OWN task, not in the task of the caller
  that started it. A caller that runs out of time (its request deadline) or
  is cancelled only stops WAITING; the refresh carries on and fills the cache
  for everyone else. Otherwise a summary slower than a caller's deadline
  could never be cached: each caller would cancel the fetch the next one then
  restarts. Because no caller bounds it, the refresh has its own ceiling
  (`config.DATABASE_SUMMARY_REFRESH_TIMEOUT_S`); it holds one direct-class
  upstream slot, at most one per database, and `aclose()` cancels it on
  shutdown. It does not inherit the starting caller's request context
  (deadline, work class, admission tally, request ID).
- TTL-based expiry. PUB-1: an EXPIRED summary is never served — not to
  waiters behind an in-flight refresh, not after a failed refresh. The
  summary is a visibility input (upstream hiding a field must close access
  within one TTL), so a stale copy could keep open what upstream has closed.
  A failed refresh re-raises exactly like a cold miss, to every caller that
  was waiting on it; it is not cached, so the next caller tries again.
- Private drift reporting: each successful refresh compares the summary with
  config.CATALOG and, when the drift fingerprint changes, logs ONE
  `catalog_drift` event (counts + fingerprint only — never names; fields
  locked in config.CATALOG_DRIFT_FIELDS). scripts/catalog_drift.py prints
  the names for operators.
- Singleton + contextvar lifecycle (identical pattern to MetadataCache /
  DatasetteClient — production reads the singleton; tests read the contextvar).
- The cache wraps a `DatasetteClient` and delegates the actual HTTP call to it.
  This keeps the cache focused on lifecycle while the client owns transport.

PERF-1 — column types. `/{db}/_zeeker_schemas.json` (column SQL types for
filter coercion and describe_table) is a second entry of the same cache, with
the same TTL, the same single-flight refresh in its own task and the same
direct-class slot and ceiling. It is not a visibility input, but the same rule
holds: an expired copy is never served. A failed read falls back to {} (the
documented fail-soft contract of `get_table_column_types`; callers merge
config.COLUMN_TYPES) and is NOT cached, so the next call retries. A 404 is a
definitive "this database has no schema table" and is cached as {}. Only
databases in config.ALLOWED_DATABASES are cached (bounded: at most six).

Memory: a few small objects per database — negligible against the <256MB budget.
"""

from __future__ import annotations

import asyncio
import contextvars
import time

import structlog

from mcp_zeeker import config
from mcp_zeeker.core import deadline
from mcp_zeeker.core.catalog import compute_drift
from mcp_zeeker.core.config_lookup import hidden_columns_for
from mcp_zeeker.core.datasette_client import (
    COLUMN_TYPES_READ_ERRORS,
    DatabaseSummary,
    DatasetteClient,
    QueryTimeoutError,
    UpstreamCallFailed,
)
from mcp_zeeker.core.upstream_limiter import DIRECT, upstream_work_class

log = structlog.get_logger()

_current: contextvars.ContextVar[DatabaseSummaryCache | None] = contextvars.ContextVar(
    "database_summary_cache", default=None
)


class DatabaseSummaryCache:
    """TTL-cached reader for upstream /{db}.json with one shared refresh per key.

    Wraps a `DatasetteClient` and caches `get_database(db)` results. Each DB
    key has at most one refresh task in flight; concurrent misses for the
    same DB wait on it — the 8-parallel-search burst pattern is the design
    target.
    """

    _singleton: DatabaseSummaryCache | None = None

    def __init__(self, client: DatasetteClient, ttl: int = 300) -> None:
        self._client = client
        self._ttl = ttl
        # Per-DB cached DatabaseSummary + last-fetch timestamp.
        self._data: dict[str, DatabaseSummary] = {}
        self._last_fetch: dict[str, float] = {}
        # Per-DB in-flight refresh (PERF-1): the single-flight handle. Present
        # only while a refresh is running.
        self._refreshes: dict[str, asyncio.Task[DatabaseSummary]] = {}
        # Last drift fingerprint logged per DB (rate limit: one event per change).
        self._drift_logged: dict[str, str] = {}
        # PERF-1: column types (`_zeeker_schemas.json`), same shape as above.
        self._types_data: dict[str, dict[str, dict[str, str]]] = {}
        self._types_last_fetch: dict[str, float] = {}
        self._types_refreshes: dict[str, asyncio.Task[dict[str, dict[str, str]]]] = {}

    @classmethod
    def current(cls) -> DatabaseSummaryCache:
        """Return the DatabaseSummaryCache bound to the current context, or
        the process-wide singleton. Raises RuntimeError if neither is set."""
        cache = _current.get()
        if cache is not None:
            return cache
        if cls._singleton is not None:
            return cls._singleton
        raise RuntimeError("DatabaseSummaryCache.current() called outside a bound scope")

    @classmethod
    def bind(cls, cache: DatabaseSummaryCache) -> contextvars.Token:
        """Bind a DatabaseSummaryCache. Sets BOTH the per-task contextvar
        (test isolation) and the process-wide singleton (production cross-task
        reads). Returns the contextvar Token for reset()."""
        cls._singleton = cache
        return _current.set(cache)

    @classmethod
    def reset(cls, token: contextvars.Token) -> None:
        """Restore the previous contextvar binding (LIFO). The process-wide
        singleton is intentionally NOT cleared — use clear_singleton() for
        that."""
        _current.reset(token)

    @classmethod
    def clear_singleton(cls) -> None:
        """Clear the process-wide singleton. Test-teardown only — production
        relies on the singleton living for the full process lifetime."""
        cls._singleton = None

    def _fresh(self, db: str) -> DatabaseSummary | None:
        cached = self._data.get(db)
        if cached is not None and (time.monotonic() - self._last_fetch.get(db, 0.0)) < self._ttl:
            return cached
        return None

    async def get_database(self, db: str) -> DatabaseSummary:
        """Return the cached DatabaseSummary for `db`, fetching from upstream
        if stale or absent. Single-flight per key: concurrent callers for the
        same DB share one upstream fetch.

        PUB-1 — never stale: an expired entry is never returned. Waiters
        wait on the in-flight refresh and read its result; a failed refresh
        re-raises to each of them (the caller maps it to
        upstream_unavailable), so a cache can never keep open what upstream
        has since hidden.

        PERF-1 — a caller cancelled here (deadline, disconnect) stops
        waiting; the shared refresh is shielded and still completes.
        """
        cached = self._fresh(db)
        if cached is not None:
            return cached
        task = self._refreshes.get(db)
        if task is None:
            # An EMPTY context: the refresh belongs to no request, so it must
            # not run under the starting caller's deadline, work class,
            # admission tally or log bindings.
            task = asyncio.get_running_loop().create_task(
                self._refresh(db), context=contextvars.Context()
            )
            self._refreshes[db] = task
            task.add_done_callback(lambda done, db=db: self._refresh_done(db, done))
        return await asyncio.shield(task)

    def _refresh_done(self, db: str, task: asyncio.Task[DatabaseSummary]) -> None:
        if self._refreshes.get(db) is task:
            del self._refreshes[db]
        if not task.cancelled():
            # Mark the failure as seen: with every waiter gone there is
            # nobody left to read it, and that is not an error to report.
            task.exception()

    async def _refresh(self, db: str) -> DatabaseSummary:
        """One upstream read of `/{db}.json`, under its own ceiling."""
        summary: DatabaseSummary | None = None
        try:
            # PERF-1: a single-flight refresh serves every waiter on this
            # key, including direct lookups. Run it in the direct class so a
            # direct lookup can never block behind a refresh queued in the
            # search share (TTL + single-flight bound it to one slot per
            # database per TTL). The budget covers the slot wait, both
            # attempts and the retry back-off.
            with (
                upstream_work_class(DIRECT),
                deadline.budget(config.DATABASE_SUMMARY_REFRESH_TIMEOUT_S) as scope,
            ):
                summary = await self._client.get_database(db)
            if scope.cancelled_caught or summary is None:
                raise QueryTimeoutError("database summary refresh exceeded its ceiling")
            self._data[db] = summary
            self._last_fetch[db] = time.monotonic()
        except Exception:
            log.warning("database_summary_cache_refresh_failed", database=db)
            # PUB-1: no stale-on-error. Re-raise like a cold miss.
            raise
        self._report_drift(db, summary)
        return summary

    # -- column types (PERF-1) ---------------------------------------------

    def _types_fresh(self, db: str) -> dict[str, dict[str, str]] | None:
        cached = self._types_data.get(db)
        if (
            cached is not None
            and (time.monotonic() - self._types_last_fetch.get(db, 0.0)) < self._ttl
        ):
            return cached
        return None

    async def get_column_types(self, db: str) -> dict[str, dict[str, str]]:
        """{table: {column: sql_type}} for `db`, cached for one TTL.

        Fail-soft like `DatasetteClient.get_table_column_types`: a failed or
        malformed read yields {} and is not cached. Never serves an expired
        copy. Single-flight; a caller that gives up (deadline, disconnect)
        stops waiting while the shared read completes.
        """
        if db not in config.ALLOWED_DATABASES:
            # Unbounded keys are never cached.
            try:
                return await self._client.read_column_types(db)
            except COLUMN_TYPES_READ_ERRORS:
                return {}
        cached = self._types_fresh(db)
        if cached is not None:
            return cached
        task = self._types_refreshes.get(db)
        if task is None:
            task = asyncio.get_running_loop().create_task(
                self._refresh_types(db), context=contextvars.Context()
            )
            self._types_refreshes[db] = task
            task.add_done_callback(lambda done, db=db: self._types_refresh_done(db, done))
        try:
            return await asyncio.shield(task)
        except COLUMN_TYPES_READ_ERRORS:
            return {}

    def _types_refresh_done(self, db: str, task: asyncio.Task) -> None:
        if self._types_refreshes.get(db) is task:
            del self._types_refreshes[db]
        if not task.cancelled():
            task.exception()

    async def _refresh_types(self, db: str) -> dict[str, dict[str, str]]:
        try:
            with (
                upstream_work_class(DIRECT),
                deadline.budget(config.DATABASE_SUMMARY_REFRESH_TIMEOUT_S) as scope,
            ):
                try:
                    types = await self._client.read_column_types(db)
                except UpstreamCallFailed as exc:
                    if exc.status != 404:
                        raise
                    types = {}  # definitive: this database has no schema table
            if scope.cancelled_caught:
                raise QueryTimeoutError("column types refresh exceeded its ceiling")
        except COLUMN_TYPES_READ_ERRORS:
            log.warning("column_types_refresh_failed", database=db)
            raise
        self._types_data[db] = types
        self._types_last_fetch[db] = time.monotonic()
        return types

    async def aclose(self) -> None:
        """Cancel any refresh still in flight and wait for it to unwind (its
        upstream slot is released). Called on shutdown and in test teardown."""
        tasks = [*self._refreshes.values(), *self._types_refreshes.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _report_drift(self, db: str, summary: DatabaseSummary) -> None:
        """Log one private `catalog_drift` event when this database's drift
        fingerprint changes (and once on first sight of any drift). Counts
        and a fingerprint only: no table or column name ever reaches a log.
        Never raises — drift reporting must not break a refresh."""
        try:
            drift = compute_drift(config.CATALOG, db, summary.tables, hidden_columns_for)
        except Exception:  # pragma: no cover — defensive
            return
        fingerprint = drift.fingerprint() if drift else ""
        if self._drift_logged.get(db, "") == fingerprint:
            return
        self._drift_logged[db] = fingerprint
        if not drift:
            return
        log.warning(
            "catalog_drift",
            database=db,
            catalog_revision=config.CATALOG_REVISION,
            undeclared_tables=len(drift.undeclared_tables),
            undeclared_columns=len(drift.undeclared_columns),
            unconfined_indexes=len(drift.unconfined_indexes),
            missing_tables=len(drift.missing_tables),
            missing_columns=len(drift.missing_columns),
            missing_indexes=len(drift.missing_indexes),
            drift_fingerprint=drift.fingerprint(),
        )

    async def force_refresh(self, db: str | None = None) -> None:
        """Force cache expiry for `db` (or all DBs if None) and re-fetch.
        Test seam and manual refresh path."""
        # float("-inf") is guaranteed stale under any monotonic() clock.
        # A 0.0 sentinel was WRONG: monotonic() is seconds-since-boot, so on
        # a freshly booted host (uptime < ttl) `now - 0.0 < ttl` read as
        # fresh and force_refresh silently did nothing.
        if db is not None:
            self._last_fetch[db] = float("-inf")
            await self.get_database(db)
        else:
            for d in list(self._data.keys()):
                self._last_fetch[d] = float("-inf")
            for d in list(self._data.keys()):
                await self.get_database(d)
