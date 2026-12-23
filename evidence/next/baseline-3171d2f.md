# Offline baseline — commit 3171d2f (PR 0, PRD stage 0 / PERF-1)

**These are offline mock numbers, not production latency.** The upstream is an
in-process `httpx.MockTransport` serving captured fixtures, each upstream request
sleeping a fixed 20 ms. The tool stack (FastMCP in-memory client, real handlers,
real caches) runs in one process on a developer laptop under the Claude Code
sandbox. No network, no rate limiter, no HTTP transport. Wall-clock values are
informational only and are never asserted in tests; the asserted baseline is the
request count in `tests/fixtures/contract/legacy_3171d2f/dispatch_counts.json`.

- Base commit: `3171d2f` (`main`), `SEARCH_RANKING=legacy` (no upstream token), `FTS_WARMER_ENABLED=0`
- Command (from repo root):

```
export UV_CACHE_DIR="$TMPDIR/uv-cache"
uv run python scripts/perf/offline_bench.py --latency-ms 20 --calls-c1 20 --calls-c50 100
```

- Cold = fresh caches, one call. Warm = caches populated by one prior call; p50/p95
  are per-call wall time over N calls with at most *concurrency* in flight at once.
- "peak in-flight upstream" = highest number of simultaneously outstanding
  upstream requests observed by the mock (all calls together).

## Reading the table

- `list_databases` issues 6 upstream requests on **every** call (it bypasses the
  database-summary cache), so at concurrency 50 the process had 72 upstream
  requests in flight at once. There is no process-wide bound at this commit
  (PERF-1 gap).
- Default `search` costs 8 upstream requests cold (3 discovery + per-table
  searches + schema reads) and 5 warm; scoped specialist searches fan out to 8 tables.
- p50/p95 at concurrency 50 are dominated by the single event loop and mock sleeps
  queuing, not by anything about production.

## Results

| scenario | cold upstream requests | cold wall ms |
|---|---:|---:|
| list_databases | 6 | 308 |
| list_tables | 2 | 101 |
| describe_table | 4 | 131 |
| search_defaults | 8 | 155 |
| search_databases_explicit | 6 | 110 |
| search_databases_json_string | 2 | 85 |
| search_specialist_scope | 9 | 102 |
| search_zero_hits | 9 | 76 |
| search_one_table_failed | 8 | 132 |
| query_table_light | 3 | 211 |
| query_table_columns | 3 | 139 |
| query_table_filter | 3 | 162 |
| query_table_cursor_roundtrip | 5 | 168 |
| fetch_hit | 2 | 76 |

| scenario | concurrency | calls | upstream req/call (warm) | peak in-flight upstream | p50 ms | p95 ms |
|---|---:|---:|---:|---:|---:|---:|
| list_databases | 1 | 20 | 6.00 | 6 | 37 | 86 |
| list_databases | 50 | 100 | 6.00 | 72 | 359 | 508 |
| list_tables | 1 | 20 | 1.00 | 1 | 27 | 30 |
| list_tables | 50 | 100 | 1.00 | 7 | 287 | 401 |
| describe_table | 1 | 20 | 2.00 | 1 | 59 | 78 |
| describe_table | 50 | 100 | 2.00 | 16 | 311 | 373 |
| search_defaults | 1 | 20 | 5.00 | 5 | 66 | 81 |
| search_defaults | 50 | 100 | 5.00 | 30 | 1230 | 1375 |
| search_databases_explicit | 1 | 20 | 4.00 | 4 | 62 | 82 |
| search_databases_explicit | 50 | 100 | 4.00 | 16 | 1275 | 1407 |
| search_databases_json_string | 1 | 20 | 1.00 | 1 | 54 | 88 |
| search_databases_json_string | 50 | 100 | 1.00 | 8 | 596 | 668 |
| search_specialist_scope | 1 | 20 | 8.00 | 8 | 52 | 73 |
| search_specialist_scope | 50 | 100 | 8.00 | 40 | 1094 | 1235 |
| search_zero_hits | 1 | 20 | 8.00 | 8 | 53 | 71 |
| search_zero_hits | 50 | 100 | 8.00 | 40 | 659 | 850 |
| search_one_table_failed | 1 | 20 | 5.00 | 5 | 53 | 80 |
| search_one_table_failed | 50 | 100 | 5.00 | 25 | 1030 | 1155 |
| query_table_light | 1 | 20 | 2.00 | 1 | 75 | 100 |
| query_table_light | 50 | 100 | 2.00 | 15 | 341 | 386 |
| query_table_columns | 1 | 20 | 2.00 | 1 | 48 | 64 |
| query_table_columns | 50 | 100 | 2.00 | 28 | 142 | 202 |
| query_table_filter | 1 | 20 | 2.00 | 1 | 45 | 46 |
| query_table_filter | 50 | 100 | 2.00 | 45 | 129 | 197 |
| query_table_cursor_roundtrip | 1 | 20 | 4.00 | 1 | 89 | 91 |
| query_table_cursor_roundtrip | 50 | 100 | 4.00 | 50 | 203 | 232 |
| fetch_hit | 1 | 20 | 1.00 | 1 | 23 | 23 |
| fetch_hit | 50 | 100 | 1.00 | 35 | 64 | 78 |
