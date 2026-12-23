# Error Catalog

Zeeker emits exactly 11 error codes. The error codes are locked — the server will never emit a
code outside this catalog. Most errors are returned as MCP `ToolError` responses. The
`rate_limited` code is the exception: it is returned as an HTTP 429 response by the ASGI
rate-limit middleware **before** any tool is called — it is never a ToolError.

## Error Codes

| Code | Where raised | Trigger | Meaning |
|------|-------------|---------|---------|
| `unknown_database` | `core/visibility.py:raise_unknown_database` | `database` parameter not in the four allowed databases | The requested database does not exist or is not accessible |
| `unknown_table` | `core/visibility.py:raise_unknown_table` | `table` parameter not found among visible tables (includes hidden tables — no side-channel) | The requested table does not exist or is not accessible |
| `unknown_column` | `core/visibility.py:raise_unknown_column`, `core/filter_compiler.py:115` (defense-in-depth) | Column name in `filters`, `sort`, or `columns` not in the table's available columns | The requested column does not exist or is not accessible |
| `invalid_filter_op` | `core/filter_compiler.py` (multiple sites) | Unrecognized `op` value in a filter clause | The filter operator is not one of the 13 supported operators |
| `invalid_cursor` | `tools/retrieval.py` (multiple sites), `core/cursor.py` (`decode_directory_cursor`) | Opaque cursor malformed, expired, or provided with a different query shape; for `list_databases(view="collections")`, a cursor from another catalog revision, `q` or `limit`, or from `query_table` | The pagination cursor is invalid for this query |
| `invalid_query` | `core/visibility.py:raise_invalid_query`, `core/visibility.py:raise_invalid_search_scope`, `core/visibility.py:raise_uncitable_fragment_query`, `tools/search.py`, `core/directory.py`, `tools/retrieval.py` (`fetch`) | Empty search query, every dispatched search target rejected the query (HTTP 400), an invalid search scope (see [Search scope errors](#search-scope-errors)), a fragment-table `query_table` call without its parent filter (see [Uncitable passage queries](#uncitable-passage-queries)), or `fetch` on a table whose URL is a declared unique key when more than one record has that URL (`invalid_query: more than one record has this URL; read them with query_table using an exact filter on the table's URL column`); for `list_databases`: unsupported `view`, `q` empty or over 100 characters, `limit` outside 1–20, or `q`/`limit`/`cursor` supplied with the live `databases` view | The query is malformed or empty, or the requested scope cannot be searched |
| `unsupported_table_for_fetch` | `core/visibility.py:raise_unsupported_table_for_fetch` | `fetch` called on a table without a URL column | This table does not support single-record fetch by URL |
| `not_found` | `core/visibility.py:raise_not_found` | `fetch` called with a URL that matches no row | No record was found at the given URL |
| `query_timeout` | `core/errors.py:raise_query_timeout` (raised by `core/middleware/deadline.py`) | A `list_tables`, `describe_table`, `query_table` or `fetch` call ran past its request deadline (see [Deadlines and busy search capacity](#deadlines-and-busy-search-capacity)) | The call did not finish within the server's time budget |
| `rate_limited` | `core/middleware/rate_limit.py` (ASGI 429 body only — **never a ToolError**) | Request count exceeds burst, sustained, or daily limit | See [Rate Limits](rate-limits.md) for retry semantics |
| `upstream_unavailable` | `core/errors.py:raise_upstream_unavailable`, `core/errors.py:raise_search_unavailable`, `core/errors.py:raise_search_shed`, `core/errors.py:raise_search_deadline`, `tools/retrieval.py:263,493,716` | Upstream Datasette returned 5xx, timed out or failed after retry; no planned `search` target completed (see [Search with no completed target](#search-with-no-completed-target)); or a `search` could not be started or finished in time (see [Deadlines and busy search capacity](#deadlines-and-busy-search-capacity)) | The upstream data source is temporarily unavailable, or the server is too busy to run the search right now |

## Error Response Shape

All ToolErrors (all codes except `rate_limited`) are returned as MCP error responses:

```json
{
  "error": {
    "code": -32000,
    "message": "unknown_table: Table 'foo' not found"
  }
}
```

## Search scope errors

`search` rejects an invalid scope **before any upstream request**, with code
`invalid_query` and one of five fixed messages. None of them repeats the caller's
collection ID, database or query; each says what to do instead.

| Message | When | Correction |
|---------|------|------------|
| `invalid_query: collections must list 1 to 9 collection IDs; omit it to search by database` | `collections` is an empty list or lists more than 9 IDs (counted before duplicates are removed) | Pass 1–9 IDs, or omit `collections` |
| `invalid_query: pass either databases or collections, not both` | `collections` is given together with any non-null `databases`, including an empty list | Pass one selector: with `collections`, omit `databases` or pass null |
| `invalid_query: unknown collection ID; list valid IDs with list_databases(view="collections")` | An ID is not a collection. IDs match exactly: no case folding, trimming, aliases or database names | Read the IDs from the collection directory |
| `invalid_query: a selected collection cannot be searched; citing-cases is structured-query only, use query_table` | A selected collection has no search channel (today only `citing-cases`) | Use `query_table` with an exact filter |
| `invalid_query: search scope too broad; select fewer collections or databases` | The plan would exceed 32 table/channel pairs. The plan is never truncated | Select fewer collections or databases |

An unknown entry in `databases` still fails with `unknown_database`. An argument of the
wrong JSON type (for example a number in `collections`) is rejected by schema validation
like any other argument, before the tool runs.

## Uncitable passage queries

`query_table` on a `*_fragments` table without an exact filter on the parent's URL column
fails before the fragment or parent table is read (only the cached table metadata is
consulted) with `invalid_query: fragment rows can only be cited
through their parent; add an exact filter on the parent's URL column`. Passages carry no URL
of their own, so without the parent join no returned row could be cited (EVID-1). The
message is a fixed literal and repeats nothing the caller sent.

## Search with no completed target

`search` never answers a search in which nothing ran with an empty list — that would read
as "no matches". When **no** planned target completes, it fails:

| Message | When |
|---------|------|
| `upstream_unavailable: all search targets failed` | No target completed: every dispatched target failed or timed out, and/or no target could be dispatched (no index, table or metadata available for anything in scope) |
| `invalid_query: query syntax not supported` | Every dispatched target answered HTTP 400. A timed-out or cancelled target has no status, so a timeout is never reported as `invalid_query` |

Both carry the request ID. When at least one target completes the call succeeds; the gaps
are counted in `pagination.failed_tables` and listed in `pagination.coverage`
(see [the envelope reference](envelope.md#search-coverage)). HTTP transport errors and the
`rate_limited` 429 are unchanged.

## Deadlines and busy search capacity

Every tool call has one end-to-end deadline. When it runs out, or when a search cannot be
started in time, the call fails with one of these fixed messages (plus the request ID). No
new error code is involved.

| Message | Tool | When | What to do |
|---------|------|------|------------|
| `query_timeout: Query timed out` | `list_tables`, `describe_table`, `query_table`, `fetch` | The call as a whole ran past its deadline (12 s by default). A single upstream request that times out on its own still fails as before, with `upstream_unavailable` | Retry; for `query_table`, narrow the filter or lower `limit` |
| `upstream_unavailable: search capacity is busy; retry later` | `search` | The server is running as many searches as its upstream capacity allows, and this one could not be started within its time budget. Nothing was searched | Retry after a short pause, or search fewer collections or databases |
| `upstream_unavailable: search did not finish in time; retry later` | `search` | The whole call ran past its deadline before a response could be built (rare: search normally stops its own work earlier and returns what completed) | Retry, with a narrower scope |
| `upstream_unavailable: upstream call failed` | `list_databases` | The whole call ran past its deadline (its per-database probes normally time out first, with their own message) | Retry |

A `search` whose time runs out **after** some targets completed is not an error: it returns
the completed targets' results, counts the rest in `pagination.failed_tables`, and reports
each of them in `pagination.coverage` as `failed` with reason `deadline`.

These are worst-case bounds, not expected latencies. A request cancelled because the client
disconnected produces no error at all.

## Prompt errors

`prompts/get` failures are JSON-RPC errors, not `ToolError`s, so they do not use code
`-32000`. They add no code to the catalog, and their messages are fixed literals that
never contain the prompt name, an argument, the rendered prompt or a traceback.

| JSON-RPC code | Message | When |
|---------------|---------|------|
| `-32602` | `invalid_query: Missing or invalid prompt arguments [request_id: <hex>]` | A required argument is missing or fails validation |
| `-32602` | `invalid_query: Unknown prompt [request_id: <hex>]` | No prompt has that name |
| `-32603` | `Prompt could not be rendered [request_id: <hex>]` | The server failed while rendering the prompt |
| `-32602` | `Invalid request parameters` | An argument value is not a string; the MCP SDK rejects it before Zeeker sees it, so the message has no request ID (the `X-Request-ID` response header has it) |

`Prompt could not be rendered` has no catalog prefix. Only treat the text before the
first `: ` as a code when it is one of the 11 codes above.

## rate_limited Response Shape

HTTP 429 with body:

```json
{
  "error": "rate_limited",
  "retry_after_seconds": 42
}
```

The `Retry-After` HTTP header is also set to the same value in seconds. See
[Rate Limits](rate-limits.md) for the full retry semantics.

## Security Note

Error messages contain only structural identifiers (database names, table names, column names,
operator names). User-supplied filter values, query strings, and URL parameters are **never**
echoed in error messages or log lines. This prevents injection of hostile content into error
responses that might be fed back to an LLM (INJ-05).
