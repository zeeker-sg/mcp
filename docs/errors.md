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
| `invalid_query` | `core/visibility.py:raise_invalid_query`, `tools/search.py`, `core/directory.py`, `core/middleware/error_enrichment.py` (argument validation, unknown tool, prompts, resources) | Empty search query, or all-upstream-400 result from FTS5; for `list_databases`: unsupported `view`, `q` empty or over 100 characters, `limit` outside 1–20, or `q`/`limit`/`cursor` supplied with the live `databases` view | The query is malformed or empty |
| `unsupported_table_for_fetch` | `core/visibility.py:raise_unsupported_table_for_fetch` | `fetch` called on a table without a URL column | This table does not support single-record fetch by URL |
| `not_found` | `core/visibility.py:raise_not_found` | `fetch` called with a URL that matches no row | No record was found at the given URL |
| `query_timeout` | `core/errors.py:raise_query_timeout`, `core/datasette_client.py` | Upstream Datasette request timed out | The upstream query exceeded the server's timeout budget |
| `rate_limited` | `core/middleware/rate_limit.py` (ASGI 429 body only — **never a ToolError**) | Request count exceeds burst, sustained, or daily limit | See [Rate Limits](rate-limits.md) for retry semantics |
| `upstream_unavailable` | `core/errors.py:raise_upstream_unavailable`, `tools/retrieval.py:263,493,716`, `tools/search.py:209` | Upstream Datasette returned 5xx or failed after retry | The upstream data source is temporarily unavailable |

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
| `upstream_unavailable: upstream call failed` | Upstream Datasette failed (5xx, connection error or timeout) |
| `Tool call failed` | An unexpected server fault. No code: the 11 codes are a closed set, so treat this as retryable-unknown |

`not_found` and `unsupported_table_for_fetch` name the `database.table` the caller asked
for; they are raised only after both names have been validated as public.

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
- **Success payloads are unchanged.** Structured content and the text block of successful
  calls keep the 3171d2f shape (no new keys, no new nulls); new tool arguments are optional.

## Security Note

Error messages are fixed literals. They do not echo caller input — not even a database,
table, column, tool or argument name the caller typed — except `not_found` and
`unsupported_table_for_fetch`, which name a database and table only after both are validated
as public. User-supplied filter values, query strings and URL parameters are **never** echoed
in error messages or log lines. This prevents injection of hostile content into error
responses that might be fed back to an LLM (INJ-05).
