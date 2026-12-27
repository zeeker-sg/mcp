# Provenance Envelope

Every Zeeker tool response is wrapped in a provenance envelope. The envelope is a JSON object
with three top-level keys:

```json
{
  "data": [...],
  "provenance": {...},
  "pagination": {...}
}
```

## Envelope Shape

### `data`

An array of row objects. The exact fields per row depend on the tool and the `columns`
parameter. Every row includes a `_citation` field at the top level (see below).

### `provenance`

Citation-ready provenance for the entire response. Shape (from `core/envelope.py`):

```json
{
  "source": "data.zeeker.sg",
  "database": "pdpc",
  "table": "enforcement_decisions",
  "retrieved_at": "2026-05-17T10:00:00Z",
  "license": "CC-BY-4.0",
  "license_url": "https://creativecommons.org/licenses/by/4.0/",
  "attribution": "Zeeker (zeeker.sg) — curated Singapore legal datasets"
}
```

| Field | Type | Description |
|-------|------|-------------|
| `source` | string | Always `"data.zeeker.sg"` |
| `database` | string or null | Database name; null for multi-database responses |
| `table` | string or null | Table name; null for multi-table responses |
| `retrieved_at` | ISO 8601 string | UTC timestamp when the tool call started |
| `license` | string | License name; `"mixed"` for multi-database responses |
| `license_url` | string or null | License URL; null for multi-database responses |
| `attribution` | string | Always `"Zeeker (zeeker.sg) — curated Singapore legal datasets"` |

### `pagination`

Optional. Present when the response has pagination state or search metadata.

```json
{
  "next_cursor": "eyJkaWdlc3QiOiAi...",
  "truncated": false,
  "upstream_total_hits": {},
  "failed_tables": 0
}
```

| Field | Type | Description |
|-------|------|-------------|
| `next_cursor` | string or null | Opaque cursor for the next page; pass to `query_table` as `cursor` |
| `truncated` | boolean | Whether the upstream response was truncated |
| `upstream_total_hits` | object | For `search` results: `{"db.table": total_count}` for each search target that completed with a known count. A target that failed, was skipped, or whose count is unknown has no entry (never a `0`). A passage total is keyed by its passage table (`"db.<table>_fragments"`) and counts matching parent documents; do not add it to the parent's own total |
| `failed_tables` | integer | For `search` results: the number of planned search targets that did **not** complete — targets that failed or timed out **and** targets skipped before dispatch (no index, table or metadata unavailable). `0` means every target in scope was searched. Greater than `0` means the results are incomplete |
| `coverage` | object | `search` only, and only for a collection search or `include_coverage=true`; otherwise the key is **absent** (not `null`). See [Search coverage](#search-coverage) |

### Search coverage

`pagination.coverage` says which parts of the requested search ran. It is returned when
`search` is called with `collections`, or with `include_coverage=true`; every other response
omits the key, so existing clients see the shape they always have.

```json
{
  "version": 1,
  "revision": "2026-12-27.1",
  "collections": ["guidance"],
  "channels": ["record"],
  "query_status": "partial",
  "limited": false,
  "targets": [
    {"collection": "guidance", "table": "guidance_by_topic", "channel": "record", "status": "completed", "hits": 0},
    {"collection": "guidance", "table": "regulatory_guidance", "channel": "record", "status": "skipped", "reason": "index_missing", "next": "query_table"}
  ]
}
```

Read that example as: *no matches in topic guidance; regulatory guidance could not be
searched; check that table directly.*

| Field | Type | Description |
|-------|------|-------------|
| `version` | integer | Always `1` |
| `revision` | string | Catalog revision the scope was resolved against |
| `collections` | array of string | The collection IDs searched (resolved from `collections`, `databases` or the default scope) |
| `channels` | array | Search modes configured for this call: `record` (a table's own index) and, when passage search is on, `passage` (body-text passages, reported under the public parent table) |
| `query_status` | string | `complete`: every target completed. `partial`: some completed, others did not — the rows returned are usable but the search is incomplete, even when no row was returned |
| `limited` | boolean | `true` when there are more matches than were returned: ranking clipped the list to `limit`, a target has more matches than were fetched, an upstream response was capped, or a completed target's count is unknown. Narrow the query or the scope, or page the table with `query_table` |
| `targets` | array | Exactly one entry per collection, table and channel in scope, in a stable order |

Each target is one of:

| `status` | Other fields | Meaning |
|----------|--------------|---------|
| `completed` | `hits` (integer, or `null` when the count is unknown) | The target was searched. `hits: 0` means no match in that table and channel |
| `skipped` | `reason`, `next` | The target was not searched |
| `failed` | `reason`, `next` | The target was searched but gave no usable answer |

A `skipped` or `failed` target is never a zero: it has no `hits`.

| `reason` | `status` | Meaning |
|----------|----------|---------|
| `index_missing` | skipped | No reviewed full-text index is available for this table and channel |
| `source_missing` | skipped | The table is not available right now |
| `metadata_unavailable` | skipped | The database's metadata could not be read |
| `preview_unresolvable` | skipped | The table has no title or link column to build a result row from |
| `timeout` | failed | Upstream timed out or interrupted the query |
| `deadline` | failed | The search ran out of time before this target answered |
| `upstream_error` | failed | Upstream returned an error or could not be reached |
| `uncitable_record` | failed | A matching record had no source link, so no citable row could be built |

| `next` | What to do |
|--------|------------|
| `query_table` | Query the named table directly with `query_table` (structured filters) |
| `narrow_scope` | Repeat `search` with fewer collections or databases |
| `retry_later` | Nothing to change; try again later |

`reason` and `next` are closed sets chosen by the server. A coverage block never contains an
index name, a passage-table name or upstream error text. When **no** target completes,
`search` returns an error (`upstream_unavailable`, or `invalid_query` when upstream rejected
the query) rather than an empty list — see [errors](errors.md).

### Evidence labels on coverage rows

A search that reports coverage (a `collections` search, or `include_coverage=true`) also
labels every row, so evidence from different sources can be told apart and retrieved.
The labels come from the reviewed catalog declaration of the row's table and the search
target that produced it — never from upstream text, never guessed. They cost no upstream
request. A search **without** coverage returns the rows exactly as before: no label key and
no `null` is added.

| Field | Type | Description |
|-------|------|-------------|
| `collection` | string | The collection the row was searched through (`list_databases(view="collections")`) |
| `source_type` | string | The kind of evidence the table holds: `court_decision`, `enforcement_decision`, `regulatory_guidance`, `government_announcement`, `parliamentary_record` (the publisher's own record) or `case_summary`, `case_metadata`, `model_extraction`, `commentary`, `press_report`, `reference_material` (written about a source) |
| `summary_origin` | string | Who wrote the row's `summary`: `publisher`, `zeeker_ai`, `model_extraction`, `none` (the table has no summary) or `unknown` — an unknown origin is always marked explicitly |
| `text_policy` | string | What the body text may be used for: `allowed`, `process-only` or `unreviewed`. This is the text permission; `license` on the same row is the metadata (index) licence |
| `lookup` | object | How to retrieve this record with a public tool (below) |

`lookup` is one of:

- `{"tool": "fetch", "arguments": {"database", "table", "url"}, "if_ambiguous": {...}}` —
  only where the table's URL is a reviewed one-row-per-URL key (judgments, PDPC enforcement
  decisions, Hansard reports) and `fetch` is open for the table right now. If more than one
  record turns out to share that URL, `fetch` fails with `invalid_query` instead of returning
  one of them; `if_ambiguous` is then the route to use: `{"tool": "query_table",
  "arguments": {"database", "table", "filters": [<locator> exact <url>, <date column> exact
  <date>]}}`. The date filter is added only when the row's own `date` is a strict ISO-8601
  calendar date or date-time (`YYYY-MM-DD`, or `YYYY-MM-DDThh:mm[:ss[.ffffff]][Z|±hh:mm]`,
  checked by shape and by parsing); the title is never copied. It may return more than one
  record, all stored at that URL and including this one: compare each returned row's title
  and date (data, like any row) with the hit;
- `{"tool": "query_table", "arguments": {"database", "table", "filters": [{"column": <citation
  locator>, "op": "exact", "value": <url>}]}}` — every other table. It returns every row that
  shares the locator (for example several guidance records on one page), never an arbitrary
  first one;
- `{"publisher_url": <url>}` — when no public tool can select the row (fail-closed fallback;
  not produced by the current catalog).

Pass `lookup.arguments` to `lookup.tool` unchanged. No `primary source` pointer is given for
summaries and commentary: the catalog does not yet declare which record a derived row is
about, so the row's own `url` is its only locator.

Example — `search(query="retention", collections=["guidance", "enforcement"], limit=2)`
(synthetic fixture rows, `bm25_rrf`; `provenance` and `pagination` as in the sections above):

```json
{
  "data": [
    {
      "title": "enforcement_decisions title 0",
      "date": "2026-01-01",
      "summary": "enforcement_decisions summary 0",
      "url": "https://example.test/pdpc/enforcement_decisions/0",
      "database": "pdpc",
      "table": "enforcement_decisions",
      "_score": -1.0,
      "match_context": "match context 0",
      "license": "CC-BY-4.0",
      "license_url": "https://creativecommons.org/licenses/by/4.0/",
      "_citation": "PDPC enforcement: enforcement_decisions organisation 0 — enforcement_decisions title 0 (2026-01-01) — https://example.test/pdpc/enforcement_decisions/0",
      "_fused_score": 0.01639344262295082,
      "collection": "enforcement",
      "source_type": "enforcement_decision",
      "summary_origin": "unknown",
      "text_policy": "process-only",
      "lookup": {
        "tool": "fetch",
        "arguments": {
          "database": "pdpc",
          "table": "enforcement_decisions",
          "url": "https://example.test/pdpc/enforcement_decisions/0"
        },
        "if_ambiguous": {
          "tool": "query_table",
          "arguments": {
            "database": "pdpc",
            "table": "enforcement_decisions",
            "filters": [
              {
                "column": "decision_url",
                "op": "exact",
                "value": "https://example.test/pdpc/enforcement_decisions/0"
              },
              {"column": "decision_date", "op": "exact", "value": "2026-01-01"}
            ]
          }
        }
      }
    },
    {
      "title": "regulatory_guidance title 0",
      "date": "2026-01-01",
      "summary": "regulatory_guidance summary 0",
      "url": "https://example.test/pdpc/regulatory_guidance/0",
      "database": "pdpc",
      "table": "regulatory_guidance",
      "_score": -1.0,
      "match_context": "match context 0",
      "license": "CC-BY-4.0",
      "license_url": "https://creativecommons.org/licenses/by/4.0/",
      "_citation": "PDPC regulatory guidance: regulatory_guidance title 0 (2026-01-01) — https://example.test/pdpc/regulatory_guidance/0",
      "_fused_score": 0.01639344262295082,
      "collection": "guidance",
      "source_type": "regulatory_guidance",
      "summary_origin": "publisher",
      "text_policy": "process-only",
      "lookup": {
        "tool": "query_table",
        "arguments": {
          "database": "pdpc",
          "table": "regulatory_guidance",
          "filters": [
            {
              "column": "page_url",
              "op": "exact",
              "value": "https://example.test/pdpc/regulatory_guidance/0"
            }
          ]
        }
      }
    }
  ]
}
```

## Per-Row `_citation`

Every row in `data` includes a `_citation` field at the top level. This is a synthesized
citation string combining the row's key fields (URL, date, name, etc.) with the `retrieved_at`
timestamp. Use this as the citation anchor when quoting the row in a response.

Example: `"PDPC enforcement: Organisation X — Decision Title (2023-11-15) — https://www.pdpc.gov.sg/..."`

Every public table declares the column that holds its **source locator** (its URL). A row
whose locator is blank or missing is never served as evidence: in `search` its target fails
(`uncitable_record` in coverage), and `query_table` / `fetch` fail with
`upstream_unavailable` — the row is never dropped silently and never cited by a timestamp
alone. A passage (`*_fragments`) row is cited through its parent:
`"<parent URL> at [<paragraph number>]"`, with the pinpoint omitted when the passage has
none; the parent URL is the one the call's exact parent filter matched.

### Licence when the terms conflict

`sg-gov-newsrooms` licence metadata conflicts (the index is configured as CC-BY-4.0 while the
publishers' terms say "All rights reserved"). Until a data steward resolves it, every
response for that database — row `license`, `provenance.license`, `list_databases` and
`_policy` — carries `"Reuse terms unconfirmed (conflicting licence metadata); no reuse
rights are granted"` with `license_url: null` (never `""`), whatever the upstream metadata says, cold cache or
warm. The text policy is `process-only`, and the feeds' `summary` and `content_text` are
withheld on every route: `query_table`, `fetch`, `describe_table` and search never return
them (naming one is `unknown_column`, as for a column that does not exist), the search
preview `summary` is `null` with no `match_context`, and search matches release titles
only.

## `retrieved_content` — Heavy Text Separation

When heavy text columns are requested via `columns=[...]` in `query_table`, those columns
appear **nested** under a `retrieved_content` key in each row — never at the top level.

```json
{
  "title": "Breach of the PDPA by Organisation X",
  "decision_date": "2023-11-15",
  "_citation": "...",
  "retrieved_content": {
    "content_text": "The full text of the decision...",
    "_policy": {
      "source": "Personal Data Protection Commission (PDPC) Singapore",
      "license": "Copyright Government of Singapore",
      "license_url": "https://www.pdpc.gov.sg/terms-and-conditions",
      "redistribution": "process-only"
    }
  }
}
```

Heavy columns (defined in `config.HEAVY_COLUMNS`):
`content_text`, `full_text`, `html_raw`, `footnote_text`, `figure_descriptions`, `text`

The `_policy` block inside `retrieved_content` describes the content's source, license, and
whether redistribution is permitted. See [Injection Resistance](injection-resistance.md) for
why heavy columns are separated structurally.

## Factory Variants

Four factory methods construct envelopes; each corresponds to a tool type:

### `for_database_list`

Used by: `list_databases`

Multi-database response. `database=null`, `table=null`, `license="mixed"`. Per-row license
and license_url are populated individually for each database row.

### `for_table_list`

Used by: `list_tables`

Single-database, multi-table response. `database` is set; `table=null`. License sourced from
upstream metadata or `config.LICENSES` fallback.

### `for_rows`

Used by: `describe_table`, `query_table`, `fetch`

Single-database, single-table response. Both `database` and `table` are set. Includes optional
`pagination` block.

### `for_search_results`

Used by: `search`

Multi-database search response. `database=null`, `table=null`, `license="mixed"`. The
`pagination` block carries `upstream_total_hits` (per-table hit counts), `failed_tables`
(planned targets that did not complete) and, on request, `coverage`. Per-row `license`, `license_url`, and `_citation` are populated by the search
fan-out orchestrator from each source table.

## Example: Full Search Envelope

```json
{
  "data": [
    {
      "title": "Breach of the PDPA by Healthcare Org",
      "date": "2023-08-10",
      "summary": "Healthcare organisation failed to protect patient data...",
      "url": "https://www.pdpc.gov.sg/decisions/...",
      "database": "pdpc",
      "table": "enforcement_decisions",
      "license": "CC-BY-4.0",
      "license_url": "https://creativecommons.org/licenses/by/4.0/",
      "_citation": "PDPC enforcement: Healthcare Org — Breach of the PDPA (2023-08-10) — https://..."
    }
  ],
  "provenance": {
    "source": "data.zeeker.sg",
    "database": null,
    "table": null,
    "retrieved_at": "2026-05-17T10:00:00Z",
    "license": "mixed",
    "license_url": null,
    "attribution": "Zeeker (zeeker.sg) — curated Singapore legal datasets"
  },
  "pagination": {
    "next_cursor": null,
    "truncated": false,
    "upstream_total_hits": {
      "pdpc.enforcement_decisions": 45
    },
    "failed_tables": 0
  }
}
```
