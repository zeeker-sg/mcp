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
| `invalid_query` | `core/visibility.py:raise_invalid_query`, `tools/search.py`, `core/directory.py` | Empty search query, or all-upstream-400 result from FTS5; for `list_databases`: unsupported `view`, `q` empty or over 100 characters, `limit` outside 1–20, or `q`/`limit`/`cursor` supplied with the live `databases` view | The query is malformed or empty |
| `unsupported_table_for_fetch` | `core/visibility.py:raise_unsupported_table_for_fetch` | `fetch` called on a table without a URL column | This table does not support single-record fetch by URL |
| `not_found` | `core/visibility.py:raise_not_found` | `fetch` called with a URL that matches no row | No record was found at the given URL |
| `query_timeout` | `core/errors.py:raise_query_timeout`, `core/datasette_client.py` | Upstream Datasette request timed out | The upstream query exceeded the server's timeout budget |
| `rate_limited` | `core/middleware/rate_limit.py` (ASGI 429 body only — **never a ToolError**) | Request count exceeds burst, sustained, or daily limit | See [Rate Limits](rate-limits.md) for retry semantics |
| `upstream_unavailable` | `core/errors.py:raise_upstream_unavailable`, `tools/retrieval.py:263,493,716`, `tools/search.py:209` | Upstream Datasette returned 5xx or failed after retry | The upstream data source is temporarily unavailable |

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
