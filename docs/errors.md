# Error Catalog

Zeeker emits exactly 11 error codes. The error codes are locked — the server will never emit a
code outside this catalog. Most errors are returned as MCP `ToolError` responses. The
`rate_limited` code is the exception: it is returned as an HTTP 429 response by the ASGI
rate-limit middleware **before** any tool is called — it is never a ToolError.

## Error Codes

| Code | Where raised | Trigger | Meaning |
|------|-------------|---------|---------|
| `unknown_database` | `core/visibility.py:raise_unknown_database` | `database` parameter is not one of the six allowed databases (hidden and nonexistent names give the same message) | The requested database does not exist or is not accessible |
| `unknown_table` | `core/visibility.py:raise_unknown_table` | `table` parameter not found among visible tables (includes hidden tables — no side-channel) | The requested table does not exist or is not accessible |
| `unknown_column` | `core/visibility.py:raise_unknown_column`, `core/filter_compiler.py` (defense-in-depth) | Column name in `filters`, `sort`, or `columns` not in the table's available columns | The requested column does not exist or is not accessible |
| `invalid_filter_op` | `core/filter_compiler.py` (multiple sites), `core/middleware/error_enrichment.py` (an `op` that fails schema validation) | Unrecognized `op` value in a filter clause | The filter operator is not one of the 13 supported operators |
| `invalid_cursor` | `tools/retrieval.py` (multiple sites), `core/cursor.py` (`decode_directory_cursor`) | Opaque cursor malformed, expired, or provided with a different query shape; for `list_databases(view="collections")`, a cursor from another catalog revision, `q` or `limit`, or from `query_table` | The pagination cursor is invalid for this query |
| `invalid_query` | `core/visibility.py:raise_invalid_query`, `core/visibility.py:raise_invalid_search_scope`, `core/visibility.py:raise_uncitable_fragment_query`, `tools/search.py`, `core/directory.py`, `tools/retrieval.py` (`fetch`), `core/middleware/error_enrichment.py` (argument validation, unknown tool, prompts, resources) | Empty search query, every dispatched search target rejected the query (HTTP 400), an invalid search scope (see [Search scope errors](#search-scope-errors)), a fragment-table `query_table` call without its parent filter (see [Uncitable passage queries](#uncitable-passage-queries)), or `fetch` on a table whose URL is a declared unique key when more than one record has that URL (`invalid_query: more than one record has this URL; read them with query_table using an exact filter on the table's URL column`); for `list_databases`: unsupported `view`, `q` empty or over 100 characters, `limit` outside 1–20, or `q`/`limit`/`cursor` supplied with the live `databases` view | The query is malformed or empty, or the requested scope cannot be searched |
| `unsupported_table_for_fetch` | `core/visibility.py:raise_unsupported_table_for_fetch` | `fetch` called on a table without a URL column | This table does not support single-record fetch by URL |
| `not_found` | `core/visibility.py:raise_not_found` | `fetch` called with a URL that matches no row | No record was found at the given URL |
| `query_timeout` | `core/errors.py:raise_query_timeout` (raised by `core/middleware/deadline.py`) | A `list_tables`, `describe_table`, `query_table` or `fetch` call ran past its request deadline (see [Deadlines and busy search capacity](#deadlines-and-busy-search-capacity)) | The call did not finish within the server's time budget |
| `rate_limited` | `core/middleware/rate_limit.py` (ASGI 429 body only — **never a ToolError**) | Request count exceeds burst, sustained, or daily limit | See [Rate Limits](rate-limits.md) for retry semantics |
| `upstream_unavailable` | `core/errors.py:raise_upstream_unavailable`, `core/errors.py:raise_search_unavailable`, `core/errors.py:raise_search_shed`, `core/errors.py:raise_search_deadline`, `core/middleware/error_enrichment.py` (an upstream failure that escapes a tool) | Upstream Datasette returned 5xx, timed out or failed after retry; no planned `search` target completed (see [Search with no completed target](#search-with-no-completed-target)); or a `search` could not be started or finished in time (see [Deadlines and busy search capacity](#deadlines-and-busy-search-capacity)) | The upstream data source is temporarily unavailable, or the server is too busy to run the search right now |

## Error Response Shape

A tool failure (every code except `rate_limited`) is an MCP tool **result** with
`isError: true`, no `structuredContent`, and exactly one text block:

```json
{
  "jsonrpc": "2.0",
  "id": 7,
  "result": {
    "isError": true,
    "content": [
      {"type": "text", "text": "unknown_table: Table not found [request_id: 3f2c9a0e5b7d4c1e8a6f2b9d0c4e7a15]"}
    ]
  }
}
```

The text is `<code>: <fixed message> [request_id: <hex>]`. The request ID equals the
`X-Request-ID` response header. An in-process client with no HTTP request (tests,
embedding) sees the same text without the suffix.

### Literal messages

Every message is a fixed literal. The ones a client is most likely to see:

| Text (before the request-ID suffix) | When |
|-------------------------------------|------|
| `unknown_database: Database not found` | Unknown, hidden or withheld database |
| `unknown_table: Table not found` | Unknown, hidden or withheld table |
| `unknown_column: Column not found` | Unknown, hidden or withheld column in `columns`, `sort` or `filters` |
| `invalid_query: Unknown tool` | No tool has that name |
| `invalid_query: unknown argument` | An argument the tool does not declare |
| `invalid_query: missing required argument` | A required argument is absent |
| `invalid_query: invalid argument value` | An argument fails its schema (type, range, enum) |
| `invalid_filter_op: unsupported filter operator` | A filter `op` outside the supported set |
| `invalid_cursor: cursor is malformed` | A `cursor` that fails its schema or does not decode |
| `upstream_unavailable: upstream call failed` | Upstream Datasette failed (5xx, connection error or timeout), or answered HTTP 200 with a body that is not a table answer or that contradicts itself (for example zero rows together with a positive row count, or one record at a unique URL together with a continuation token) |
| `Tool call failed` | An unexpected server fault. No code: the 11 codes are a closed set, so treat this as retryable-unknown |

`not_found` and `unsupported_table_for_fetch` name the `database.table` the caller asked
for; they are raised only after both names have been validated as public.

The other literals, by tool:

| Text (before the request-ID suffix) | When |
|-------------------------------------|------|
| `invalid_cursor: cursor does not match current request shape` | A `query_table` or directory cursor used with a different table, filter, sort, `limit`, `q`, view or catalog revision |
| `invalid_cursor: keyset cursor is malformed` | A fragment-join (`*_fragments`) cursor that does not decode |
| `invalid_filter_op: filter operator not in supported set` | Defense in depth behind schema validation of `op` |
| `invalid_filter_op: value required for this operator` | A comparison operator without a `value` |
| `invalid_filter_op: in/notin value must be a flat list of str/int/float` | `in` / `notin` with a non-list or nested value |
| `invalid_filter_op: value not coercible for operator` | A numeric or date comparison whose value cannot be converted |
| `invalid_filter_op: limit must be between 1 and 200` | `query_table` `limit` out of range |
| `invalid_filter_op: limit exceeds fragment-join cap of 100` | `query_table` on a `*_fragments` table with `limit` over 100 |
| `invalid_query: view must be 'databases' or 'collections'` | `list_databases` with another `view` |
| `invalid_query: q must be 1 to 100 characters after trimming` | `list_databases(view="collections")` with an empty or over-long `q` |
| `invalid_query: limit must be an integer from 1 to 20` | `list_databases(view="collections")` with `limit` out of range |
| `invalid_query: q, limit and cursor apply only to view='collections', not to the live databases view` | A directory option with the default live view |
| `upstream_unavailable: Database catalog not returned. Failed: <databases>. Responded: <databases>.` | `list_databases` (live view) when any database probe failed; names only configured databases |
| `not_found: No row found in <database>.<table> for the given URL` | `fetch` with a URL that matches no row |
| `invalid_query: more than one record has this URL; read them with query_table using an exact filter on the table's URL column` | `fetch` on a table whose URL is a declared unique key (judgments, PDPC enforcement decisions, Hansard reports) when more than one record is stored at exactly that URL |
| `unsupported_table_for_fetch: Table <database>.<table> has no URL column` | `fetch` on a table without a URL key |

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

HTTP 429, `Content-Type: application/json`, body (keys in this order):

```json
{"error": {"code": "rate_limited", "message": "Rate limit exceeded", "retry_after_seconds": 1, "request_id": "3f2c9a0e5b7d4c1e8a6f2b9d0c4e7a15"}}
```

The `Retry-After` header carries the same number of seconds as `retry_after_seconds`;
`request_id` equals the `X-Request-ID` header. It is returned before any MCP processing,
so it applies the same way to `tools/*`, `prompts/*` and `resources/*`. See
[Rate Limits](rate-limits.md) for the full retry semantics.

## Protocol-level errors

These are JSON-RPC errors produced outside any tool. None adds a code to the catalog and
none echoes the request.

| Where | JSON-RPC code | Message |
|-------|---------------|---------|
| `resources/read` (the server publishes no resources) | `-32602` | `invalid_query: Unknown resource [request_id: <hex>]` |
| `resources/read` handler fault | `-32603` | `Resource could not be read [request_id: <hex>]` |
| Unknown JSON-RPC method | `-32601` | `Method not found [request_id: <hex>]` (no `data`) |
| Body is not JSON (HTTP 400) | `-32700` | `Parse error [request_id: <hex>]` |
| Body is JSON but not a JSON-RPC message (HTTP 400) | `-32600` | `Invalid JSON-RPC message [request_id: <hex>]` |
| Body over 4 MB (HTTP 413) | — | Plain-text body `Request body too large` |
| `tools/call` or `prompts/get` whose `arguments` is not an object (rejected by the MCP SDK) | `-32602` | `Invalid request parameters` (no request ID in the message; it is in the `X-Request-ID` header) |
| 2026-07-28 request whose `Mcp-Method` / `Mcp-Name` header does not match the body | `-32020` | Fixed SDK text, no request ID |
| `Origin` header not on the allowlist (HTTP 403) | — | `{"error": "origin_not_allowed"}` |

## What a client can rely on

- **A closed set.** A tool error's text starts with one of the 11 codes above followed by
  `: `, or is exactly `Tool call failed`. Split on the first `: ` and compare against the
  list; anything else is not a code.
- **Fixed text.** Messages are literals. They never contain a filter value, search text,
  fetched URL, cursor, argument name or value, prompt text, upstream URL, exception
  message or traceback. Clients may match on the full literal.
- **A request ID.** Over HTTP every error message ends with `[request_id: <hex>]` (except
  the SDK-generated rows marked above), and every response carries `X-Request-ID`. Quote it
  when reporting a problem.
- **No existence oracle.** Hidden, withheld and `_`-prefixed databases, tables and columns
  produce the same message as names that do not exist.
- **Retry guidance.** `upstream_unavailable` and `Tool call failed` may succeed on retry;
  `rate_limited` succeeds after `Retry-After` seconds; every other code is a caller error and
  will fail again with the same input.
- **Success payloads are unchanged** except the corrections in the CHANGELOG migration notes
  (for example the newsroom licence, `license_url: null` and withheld summaries, and the
  widened `failed_tables`). Structured content and the text block of successful calls
  otherwise keep the 3171d2f shape (no new keys, no new nulls); new tool arguments are optional.

## Security Note

Error messages are fixed literals. They do not echo caller input — not even a database,
table, column, tool or argument name the caller typed — except `not_found` and
`unsupported_table_for_fetch`, which name a database and table only after both are validated
as public. User-supplied filter values, query strings and URL parameters are **never** echoed
in error messages or log lines. This prevents injection of hostile content into error
responses that might be fed back to an LLM (INJ-05).
