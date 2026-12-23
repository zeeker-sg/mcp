# Frozen legacy contract (COMPAT-1 / PERF-1)

`legacy_3171d2f/` freezes the public behaviour of the Zeeker MCP server at commit
`3171d2f` (the baseline for the "next" release) so that later PRs can prove,
mechanically, that legacy-shaped calls still return old-shaped responses and
that upstream work per call did not grow.

## What is frozen

| File | Meaning | Checked by |
|---|---|---|
| `tools.json` | name, description, inputSchema, outputSchema, annotations of the 6 tools | `tests/test_contract_baseline.py` (backward-compat, **not** equality) |
| `prompts.json` | name, description, arguments of the 2 prompts | same |
| `payloads/*.json` | for each representative legacy call: arguments, `is_error`, structured content **and** the text content block(s) | `tests/test_contract_payloads.py` (byte-identical) |
| `errors/*.json` | the wire shape (message text + how it surfaces to an MCP client) of every error code reachable offline | same |
| `dispatch_counts.json` | upstream requests (and their database/table paths, never query text) per legacy call, cold and warm caches | `tests/test_contract_dispatch.py` |

Payloads are captured in the suite's default offline ranking mode:
**`SEARCH_RANKING="legacy"`** (no upstream owner token => legacy FTS path, which
is what every offline test exercises), with `retrieved_at` frozen to
`2026-01-01T00:00:00Z` and the stubbed upstream in `tests/perf/harness.py`
(captured Datasette fixtures under `tests/fixtures/datasette/`). The BM25/RRF
path needs the owner token and SQL access; it is intentionally **not** frozen
here. Pydantic's version-specific docs URL is stripped from validation-error text.

Error codes: all of `docs/errors.md` except `query_timeout` are covered.
`query_timeout` is **unreachable at 3171d2f**: no tool emits it (timeouts surface as
`upstream_unavailable` from `query_table` and `list_databases`, and `list_tables`
lets the raw upstream exception text through). Those current behaviours are
frozen as-is (`errors/query_table_*`, `errors/list_*_timeout.json`).
`rate_limited` is an ASGI 429 and is captured through the middleware directly.

## Rules

1. **Never edit or regenerate anything under `legacy_3171d2f/`.** The capture
   script (`scripts/perf/capture_contract_baseline.py`) refuses to overwrite and was
   run exactly once, on `3171d2f`.
2. New optional tool arguments / output properties are fine: the schema tests only
   fail on removed or retyped legacy properties, changed defaults, narrowed
   bounds, new required inputs, or changed annotations / trailer.
3. A PR that **intentionally** changes legacy output (PRD COMPAT-1 allows
   corrections to coverage counts, citations, warnings, protected fields and
   allowed inventory; a PERF PR may also lower a dispatch count) must add an entry to
   `expected_corrections.json`, plus a CHANGELOG migration note where COMPAT-1 requires one:

   ```json
   {"corrections": [{
     "file": "payloads/list_databases.json",
     "pointer": "/0/structured_content/data/2/table_count",
     "op": "replace",
     "value": 7,
     "reason": "allowed inventory corrected: <why>",
     "pr": "#NN"
   }]}
   ```

   `op` is `replace`, `remove` or `add` (RFC 6901 pointer into the golden JSON; `file`
   is relative to `legacy_3171d2f/`, and may be `dispatch_counts.json`). The tests apply
   the corrections to the golden before comparing, so the diff stays visible in review.
   `test_corrections_file_is_well_formed` rejects entries without a `reason` and `pr`.
4. Updating a text block: the structured content and the text block are both in the
   golden, so a correction must be listed for both pointers.

## `cursor_pages/` (added after the baseline; not part of the frozen golden)

`legacy_3171d2f/` freezes a cursor round trip whose second page is page one with the
continuation removed, so it cannot tell a correct upstream `_next` token from a wrong one.
`cursor_pages/<db>__<table>__page2.json` holds a **distinct** second page (synthetic rows,
`next: null`). `tests/perf/harness.py` serves it when `legacy_env(distinct_page_two=True)`.
In every mode the mock now accepts only the exact continuation token that page one handed out
(HTTP 400 and an entry in `FakeUpstream.unexpected_next` otherwise).
