# Changelog

## [Unreleased]

### Changed — PDPC text is noted as government copyright; guidance summaries are labelled and shown

Catalog revision `2026-12-27.1`. Three decisions by the maintainer on 27 December 2026.

**Terms.** Text taken from the PDPC website is noted as `Copyright Government of Singapore`,
`redistribution: process-only`, with the PDPC's terms page as the link. It was the Singapore
Open Data Licence v1.0, `redistribution: allowed`, on enforcement decision passages and
unrecorded elsewhere.

- `pdpc.enforcement_decisions_fragments`: the `_policy` block beside passage `text` carries
  the new note. **Migration note:** `redistribution` moves from `allowed` to `process-only`.
- `pdpc.enforcement_decisions`, `pdpc.guidance_by_topic`, `pdpc.regulatory_guidance`: these
  tables have no heavy column, so no `_policy` block is served for them. Their
  `text_policy` label on coverage-enabled search rows and in the collection directory
  moves from `unreviewed` to `process-only`.
- Unchanged: the `pdpc` index licence on rows and provenance (`CC-BY-4.0`), and
  `sg-gov-newsrooms.pdpc_news` (its text stays withheld and its terms stay unconfirmed).

**Origin.** The `summary` column of `pdpc.guidance_by_topic` and `pdpc.regulatory_guidance`
is the PDPC's own page text, not generated text. Coverage-enabled search rows from the
`guidance` collection report `"summary_origin": "publisher"` in place of `"unknown"`. The
origin of the enforcement decision `summary` is still `unknown`.

**Shown.** Guidance summaries are shown the way enforcement decision summaries are.

- `search`: a guidance row carries its `summary` (it was `null`) and, in the ranked modes,
  a `match_context` quote (it was `null`).
- `query_table`: `summary` is in the default columns of both guidance tables. **Migration
  note:** a call without `columns` now returns one more key per row.
- Still closed: guidance passages are not searched and `fetch` does not support the
  guidance tables.

### Fixed — Error messages, logs and protocol errors echoed caller input or internals; idle eviction could reset the daily limit (SAFE-1, COMPAT-1)

Every error surface now returns a fixed literal plus `[request_id: <hex>]` (over
HTTP), and third-party log records are redacted when they are created. Success
payloads are unchanged by this change: a strict 3171d2f client (unknown keys forbidden,
legacy output schema) replays every scenario — with the migration-noted corrections of
the entries below applied — and an old cursor is still accepted.

- One mechanism in `ErrorEnrichmentMiddleware.on_call_tool` renders every tool
  failure: framework argument validation, unknown tool, catalogued `ToolError`s
  (passed through, request ID appended) and any other `Exception` (upstream
  failure → `upstream_unavailable` literal, anything else → `Tool call failed`;
  the server log gets only the tool name and exception class). Cancellation and
  other `BaseException`s propagate untouched.
- `resources/read`, unknown JSON-RPC methods and malformed HTTP bodies get fixed
  messages (`docs/errors.md`, "Protocol-level errors").
- Third-party stdlib loggers (`fastmcp`, `mcp`, `sse_starlette`, `httpx`,
  `httpcore`, `uvicorn`, `starlette`, `anyio`, `h11`): no tracebacks, no debug
  payloads, `mcp.*` arguments redacted, query strings stripped from httpx and
  uvicorn access lines, client address cut to the IP prefix. `clientInfo`
  strings in `session_start` / `first_request` are cut to 64 characters.
- Rate limiter: a bucket holding today's count is no longer swept by the 15-minute
  idle TTL (a client could pause and come back with a fresh 5,000). Limits are
  unchanged; memory stays bounded by `RATE_STORE_CAP`.
  Review fix: the pin is decided by the UTC date of the count, not by comparing
  idle time with the time left to midnight, which swept an 18:00 bucket (including
  a locked-out one) at 22:00. Once the date changes, yesterday's buckets fall back
  to the 15-minute idle TTL. Every client seen today is now kept until midnight, so
  the store holds up to `RATE_STORE_CAP` (100,000, about 30 MB) distinct clients per day.
- `docs/errors.md`: six databases (was "four"), the real 429 body, the tool-error
  wire shape, every literal, and a "What a client can rely on" section.

Migration — error text that changed (clients matching on the old text must update;
the code prefix is unchanged wherever there was one):

| Surface | Before | After |
|---------|--------|-------|
| Unknown/hidden database | `unknown_database: Database not found: <name>` | `unknown_database: Database not found` |
| Unknown/hidden table | `unknown_table: Table not found: <database>.<name>` | `unknown_table: Table not found` |
| Unknown/hidden column | `unknown_column: Column not found: <database>.<table>.<name>` | `unknown_column: Column not found` |
| `list_tables` upstream failure | `Error calling tool 'list_tables': <upstream exception text>` | `upstream_unavailable: upstream call failed` |
| Argument validation | pydantic text quoting the value, key and a docs URL | `invalid_query: unknown argument` / `invalid_query: missing required argument` / `invalid_query: invalid argument value` / `invalid_filter_op: unsupported filter operator` / `invalid_cursor: cursor is malformed` |
| Unknown tool | `Unknown tool: '<name>'` | `invalid_query: Unknown tool` |
| Unexpected exception in a tool | `Error calling tool '<name>': <exception text>` | `upstream_unavailable: upstream call failed` (upstream fault) or `Tool call failed` |
| `resources/read` | `Resource not found: '<uri>'`, `data: {"uri": …}` | `invalid_query: Unknown resource` (no `data`) |
| Unknown method | `Method not found`, `data: "<method>"` | `Method not found [request_id: …]` (no `data`) |
| Malformed body (HTTP 400) | `Validation error: <pydantic text quoting the body>` / `Parse error: <detail>` | `Invalid JSON-RPC message [request_id: …]` / `Parse error [request_id: …]` |

The frozen goldens are untouched; the four changed error goldens are listed in
`tests/fixtures/contract/expected_corrections.json`.

### Changed — Capacity evidence and less upstream work (PERF-1)

- **`describe_table` and `query_table` read less upstream.** Both use the
  database-summary cache for the table list and the schema document (column types), as one
  single-flight, TTL-bound (300 s), limiter-governed read per database, in its own task so
  a caller that gives up does not cancel it for the others. An expired decision is never
  served: a failed refresh after expiry fails the call. Cold `describe_table` 4 → 3
  upstream requests, warm 2 → 0; warm `query_table` 2 → 1 (cursor round trip 4 → 2).
  Payloads are unchanged; `tests/fixtures/contract/expected_corrections.json` records the
  14 lowered dispatch counts. `list_databases` (6 live requests) and `list_tables`
  (1 summary read per call) are unchanged. A schema document that is not a map
  of column name to type string is never cached: the call takes the fallback
  types and the next call reads it again (review R12).
- **New: `scripts/perf/load_report.py`**, the capacity report for the PRD section 6 gate:
  every non-fragment tool class at concurrency 50 against a mock upstream, cold and warm
  separately, on the reviewed catalog and a 10x catalog, with every answer verified (row
  identity and count, citation on every row, no coverage gap) so fast failure cannot
  pass; per-class PASS/FAIL, `--json`, exit code from the verdict. `--target-url` runs the
  same workload over the real transport against a staging host (production refused, no
  override, no bypass header, stops on the first 429, quota arithmetic first). Results:
  `evidence/next/capacity-offline.md`. Offline numbers are not production evidence; the
  30-minute staging soak is still open.
- **The staging verdict cannot be a false PASS (review).** `--target-url` now reports one
  of `PASS` (exit 0), `FAIL` (1), `INVALID` (3: stopped early by the request budget, a 429
  or a harness error, nothing sent, a requested phase or class missing), `DIAGNOSTIC` (4:
  asked for less than the gate, e.g. `--cold-only`) or `NOT_ESTABLISHED` (5: everything
  measured passes but a server-side figure is unknown). The steady-state mix is a seeded,
  unbounded stream (it ran out at call 100,001 before). `--rss-from-admin-metrics` is
  removed (it sent the soak bypass token); the server's pool-timeout count and peak RSS
  are operator inputs (`--server-metrics`, `--from-run`).
- **Capacity harness, second review.** Both runners exempt only the over-cap scope
  refusal of the all-databases search at a catalog size where the cap is exceeded; a blank
  query or any refusal at 1x now fails its class (the blank-query run used to PASS).
  `--target-url` runs require `--catalog-size 1|10`. A paced steady state never sends after
  its window or more than its rate allows; `--rate-per-minute` and `--duration` must be
  finite (rate > 0). `--server-log` counts `upstream_pool_timeout` events inside the run's
  recorded window (a log that does not cover the window = unknown, never zero); "last minus first `pool_timeouts_total`"
  is gone from the instructions (it read one timeout as zero). Rows sharing a URL are
  duplicates only when every field but the score is equal. An in-process run that covers
  less than the full offline grid (`--classes`, `--rankings`, `--catalog-sizes`,
  `--latencies-ms`, `--mixed-calls` below 100, ...) reports `DIAGNOSTIC` (exit 4) instead
  of `PASS`; a failing row
  in it is still `FAIL`. Operator tooling only: no tool response changes.
- **New log event `upstream_pool_timeout`** (`config.UPSTREAM_POOL_TIMEOUT_FIELDS`:
  `request_id`, `ip_prefix`, `work_class`, `pool_timeouts_total`; counts only). The upstream client logs one per
  connection-pool acquisition timeout, before the error is translated; the error a caller
  sees is unchanged. The in-process capacity run reads the same count.

### Changed — Evidence a caller can cite and tell apart (EVID-1)

Catalog revision `2026-12-23.2` (`2026-12-23.1` plus the newsroom text withheld on every
route, below).

- **Evidence labels on coverage rows.** A `collections` search, or any search with
  `include_coverage=true`, adds `collection`, `source_type`, `summary_origin` (`"unknown"`
  explicit), `text_policy` and `lookup` to every row. `lookup` is the public tool call that
  retrieves that record: `fetch` by URL only where the URL is a reviewed one-row key
  (judgments, PDPC enforcement decisions, Hansard reports) and fetch is open; otherwise an
  exact `query_table` filter on the table's citation locator (every row sharing it). Labels
  come from the catalog and the search plan, cost no upstream request, and contain no
  upstream text. See `docs/envelope.md` "Evidence labels on coverage rows".
  The only row values a label copies are the row's own `url` (its citation locator) and,
  inside a fetch lookup's `if_ambiguous`, its own `date` when that is a strict ISO-8601
  calendar date or date-time (checked by shape and by parsing; migration note 8).
- **Distinct evidence sharing a URL stays separate in `bm25_rrf`.** The fusion identity is
  now (table, URL) — a declared catalog fact, `RecordSearch.fusion_group`, by default the
  table itself. A passage still fuses into its own parent record; an exact score tie at one
  URL lists the primary record (court, regulator, agency, Parliament) first.
  `SEARCH_RRF_SEPARATE_SOURCES=0` restores the previous fusion exactly (rollback switch,
  default on).
  Second review (R02): "its own parent record" means the same declared parent key, not the
  same URL. `bm25_rrf` fused a passage of one `about_singapore_law` chapter into the record
  of another chapter published at the same URL (one row, credited with both matches). For
  a table that declares a parent key, hits now fuse only on an equal key — read privately
  on the record and passage paths, dropped before the response — and a hit without a
  usable key is never fused. Tables without a declared parent key keep the (table, URL)
  identity. The rollback switch still restores the URL-only fusion exactly.
- **No uncitable evidence row on any table.** Every public table declares its source
  locator. A search target whose row lacks it fails with `uncitable_record`; `query_table`
  and now `fetch` fail with `upstream_unavailable`. A passage row is cited as
  `"<parent URL> at [<paragraph number>]"` (pinpoint omitted when missing) instead of a bare
  retrieval timestamp.
  "Lacks it" means the locator is not a usable link: a string starting with `http://` or
  `https://` (any case) whose host has no whitespace and whose authority is well formed
  (port 1–65535, a valid host; review 2, R18 — see the PDPC guidance entry below). A blank,
  a placeholder (`unavailable`), a relative link or a non-string all fail; path, query and
  fragment are not inspected and the value is emitted as stored. The same check applies to the parent
  URL a passage is cited through. All 20 declared locators are URL columns (`source_url`,
  `decision_url`, `page_url`, `item_url`, `link`, `source_link`). There is no switch to
  relax it.
  Second review (R04): search no longer points at a read that cannot be cited. When a
  table's declared locator is not one of its public columns (hidden by the operator, or
  missing upstream — the two look the same), its search targets are skipped as before, and
  the coverage gap now says `"next": "retry_later"` where it said `"next": "query_table"`
  (`preview_unresolvable` and `index_missing` gaps, record and passage, every ranking mode).
  With the locator public the recommendation is unchanged.
- **Licence fallback for conflicting terms.** `sg-gov-newsrooms` (licence metadata
  conflicts) now serves `"Reuse terms unconfirmed (conflicting licence metadata); no reuse
  rights are granted"` with no licence URL, cold or warm, whatever upstream claims; its text
  policy is `process-only` and its summaries and release text are withheld (next item). The collection
  directory (`list_databases(view="collections")`) shows the same non-granting wording in
  `index_license` for the `newsrooms` collection, with `index_license_url: null` and
  `index_license_status: "conflicting"`, so the directory and the rows agree.
- **Newsroom text is withheld on every route, and search no longer matches on it.** The
  `summary` and `content_text` of the eight `sg-gov-newsrooms` feeds are not public fields
  until a data steward approves them (declared as `withheld_fields` in the catalog, revision
  `2026-12-23.2`): `fetch` does not return them, `query_table` cannot select, sort or filter on
  them, `describe_table` does not list them, and search shows neither a summary nor a
  `match_context`. A request that names one behaves exactly like a request that names a
  column that does not exist (`unknown_column`, same upstream requests), cold or warm.
  Titles, dates, categories and source links stay. The upstream search index of each feed
  covers the title and the summary, so search now matches the **title only**: `_search_title=`
  on the table API (`legacy` ranking) and a column-qualified `MATCH` on the ranked SQL paths
  (`bm25`, `bm25_rrf`), for hits, totals and the warm-up queries alike. The restriction is a
  reviewed declaration (`match_fields`); the caller's query is still only a bound parameter.
  Ranking is an operator option (second review, R09). The index's BM25 normalises by the
  token length of the whole indexed row, so the length of a withheld summary can move a title
  match up or down, and change its `_score`, whatever the column weights.
  `SEARCH_WITHHELD_TABLE_ORDER` chooses how `bm25` and `bm25_rrf` order a table that declares
  withheld fields. `bm25` is the default (also when unset or unrecognised): the table is ranked
  by BM25 like every other and serves its `_score`, as before the review. `date` orders its
  title matches on approved metadata: `published_date`, newest first (undated last), then
  title, URL and the row's other public columns; `_score` is `null`, and `_fused_score`
  reflects that position only. Matching is on the title under both settings, and `legacy` is
  unchanged (the table API never ranked by the index). Whether BM25's length normalisation
  over withheld text is acceptable is a data steward's decision; `date` is the setting that
  removes it. Migration note 11.
  `docker-compose.yml` now passes `SEARCH_WITHHELD_TABLE_ORDER` through from the host `.env`
  (third review): before, it could not be set in the production deployment. An image that
  does not know the variable ignores it.
  `SEARCH_RANKING` is not passed through yet (found in verification). Compose hands an unset
  host variable to the container as an empty string, and the image pinned in the same file
  reads an empty `SEARCH_RANKING` literally: neither `legacy` nor `bm25_rrf`, which would
  turn fusion off with the owner token and select the owner-only SQL path without it. In
  this code the setting can no longer select a ranking by accident: case and surrounding
  spaces are ignored, and an empty, blank or unrecognised value reads as unset (ranked with
  the owner token, `legacy` without it). Before, `""`, `LEGACY` or a typo all read as "not
  legacy". **Release step:** add `SEARCH_RANKING: ${SEARCH_RANKING:-}` to
  `docker-compose.yml` in the same commit that moves the image pin to a build containing
  this change; `tests/test_r3_deploy_search_settings.py` fails if the line is added while
  the pinned image still reads an empty value literally. Until then there is no
  Compose-level way back to `legacy`.
  If the index gains any column that is not declared, or loses the title, the feed's search
  channel closes (`skipped`, `index_missing`). There is no switch to re-enable the text.

#### Migration notes

1. **Coverage-enabled search rows have five more keys** (new optional properties; the output
   schema is unchanged, `data` items are free-form). Searches without coverage are
   byte-identical. Before / after, one row of `search(collections=["enforcement"])`:

   ```json
   {"title": "…", "url": "https://www.pdpc.gov.sg/…", "database": "pdpc", "table": "enforcement_decisions", "_citation": "…"}
   ```
   ```json
   {"title": "…", "url": "https://www.pdpc.gov.sg/…", "database": "pdpc", "table": "enforcement_decisions", "_citation": "…",
    "collection": "enforcement", "source_type": "enforcement_decision", "summary_origin": "unknown", "text_policy": "unreviewed",
    "lookup": {"tool": "fetch", "arguments": {"database": "pdpc", "table": "enforcement_decisions", "url": "https://www.pdpc.gov.sg/…"},
               "if_ambiguous": {"tool": "query_table", "arguments": {"database": "pdpc", "table": "enforcement_decisions", "filters": […]}}}}
   ```
   (`if_ambiguous` on fetch routes only: migration note 8.)
2. **`bm25_rrf` may return more rows per URL.** Before, a judgment, its case summary and its
   extracted issue at one URL collapsed into one row (whichever list ranked it best, scores
   summed). After, three rows, each with its own single-source score. Callers that
   de-duplicated by URL should de-duplicate by `(database, table, url)` or use the labels.
   Legacy and `bm25` ranking are unaffected. The `search` tool description no longer says
   that a document surfacing in multiple sources ranks higher.
   Second review (R02): two records of a table with a declared parent key that share a URL
   are two rows as well. Chapter A matching as a record and chapter B through a passage, one
   shared URL — before: chapter A alone, `_fused_score` 2/61, `complete`, not `limited`;
   after: chapter A and chapter B, 1/61 each.
   Second review (R08): plain `bm25` applies the same exact-tie preference, before the
   limit. Rows at the same rank of their lists that share a URL and have an equal score
   list the primary record first; nothing else moves (different URLs, unequal scores and
   `legacy` rows, which have no score, keep their order). A case note and its judgment
   tied at rank 1, `limit=1` — before: the case note; after: the judgment.
3. **Newsroom licence and summaries** (corrections in
   `tests/fixtures/contract/expected_corrections.json`, PR 8). Before:
   `"license": "CC-BY-4.0", "license_url": "https://creativecommons.org/licenses/by/4.0/",
   "summary": "ACRA has issued an urgent alert…"`. After: `"license": "Reuse terms unconfirmed
   (conflicting licence metadata); no reuse rights are granted", "license_url": null,
   "summary": null` in search rows; the same licence, with `license_url: null`, in
   `list_databases`, `provenance` and `_policy` (`redistribution: "process-only"`; its
   `license_url` was a URL before, never `""`), and no `summary` in `query_table` at all
   (note 7).
4. **Fragment tables need their parent filter.** Before, `query_table` on a `*_fragments`
   table without the exact parent-URL filter returned arbitrary passages cited by
   `"(retrieved …)"` only. After, it fails, before the table is read, with `invalid_query: fragment rows can only be
   cited through their parent; add an exact filter on the parent's URL column`. With the
   filter, `_citation` changes from `"<blank> (retrieved 2026-…)"` to
   `"https://www.elitigation.sg/gd/s/2026_SGHC_1 at [12]"`. A parent URL that matches no
   parent now returns an empty page (before: unfiltered passages of any judgment).
5. **`fetch` on a row without its source URL** now fails with `upstream_unavailable` instead
   of returning a timestamp-only citation.
6. **A locator that is not a link fails the row's call or search target on every public
   table**, not only a blank one. Before, a row whose locator column held `unavailable` was
   served with `_citation: "… — unavailable"` and a `lookup` pointing at that value. After,
   `query_table` / `fetch` fail with `upstream_unavailable: upstream call failed` and the
   search target fails (`uncitable_record`, counted in `failed_tables`). One such row fails
   the whole `query_table` page it is on.
7. **Newsroom `summary` and `content_text` are gone from every route; newsroom search is
   title-only.** Applies to `acra_news`, `agc_news`, `ccs_news`, `ipos_news`,
   `judiciary_news`, `mlaw_news`, `mom_news` and `pdpc_news`.
   - `fetch`: before, the row carried `"summary": "…"`. After, the key is absent.
   - `query_table(columns=["summary"])` or `["content_text"]`, `sort="summary"`, or a filter
     on either column: before, served (`content_text` under `retrieved_content` with a
     `process-only` `_policy`). After, `unknown_column`: the same error and the same
     upstream requests as any column that does not exist.
   - `describe_table`: before, `columns` / `available_columns` listed `content_text` and
     `summary`, and the description ended "…publication date, summary and the release on the
     agency's website (source_url)." After, neither column is listed and the description
     reads "…title, category, publication date and the release on the agency's website
     (source_url). The release text is not served; search matches titles only."
   - `search`: **recall drops**, because a release whose summary matched but whose title did
     not is no longer found. On the live index, `mlaw_news` returned 173 rows for `law`
     matching title or summary and 148 matching the title (117 matched the summary).
     `total_hits`, per-target `hits` and ranking change accordingly; rows keep
     `"summary": null, "match_context": null`. Search the title wording, or filter
     `query_table` on `title`, `category` or `published_date`.

   No frozen golden changes (the goldens were captured in `legacy` ranking against a mock
   that answers the title-only parameter like the full one), so there is no new entry in
   `expected_corrections.json`; the request-level tests in
   `tests/tools/test_newsroom_text_withheld.py` are what pin the title-only match. Whether
   any newsroom text may be served, and whether the summary may be matched on, is an open
   data-steward decision.
8. **A unique URL lookup never returns another record as this one** (review 2, R03). On the
   three tables whose URL is a declared one-row key (judgments, PDPC enforcement decisions,
   Hansard reports), `fetch` with a URL that more than one record holds used to return the
   first and log a warning. After, it fails with `invalid_query: more than one record has
   this URL; read them with query_table using an exact filter on the table's URL column`.
   No record in the current public data shares a URL on those tables, so this is a
   defensive path. Other URL-keyed tables keep the first-row answer. On every table, only
   rows stored at exactly the requested URL count: a returned row at another URL is never
   served or counted (the server logs a counts-only `fetch_stray_rows` event), and if no
   row is at exactly that URL the call fails with `upstream_unavailable: upstream call
   failed` (before: the first row was served whatever URL it held). On the three
   unique-URL tables, a stray row that took one of the two slots of the lookup makes the
   answer `upstream_unavailable` too, unless the answer's own count shows that every
   matching row was returned: otherwise a second record at exactly that URL could have
   been hidden. The same holds with no stray row (third review): one record at exactly
   the URL is served only when the answer does not itself say further rows match. A
   `filtered_table_rows_count` above the rows returned, a continuation token (`next`),
   the truncation flag, or a count that is not a non-negative integer or null makes the
   answer `upstream_unavailable` (the server logs `fetch_inconsistent_answer` with the
   database and table only). A null or absent count is the upstream's own count query
   timing out and says nothing, so one row with no token and no truncation is still
   served; two rows at exactly the URL keep the `invalid_query` error. A coverage row whose
   `lookup` is `fetch` gains `if_ambiguous` (additive): `{"tool": "query_table",
   "arguments": {"database", "table", "filters": [<locator> exact <url>, <date column>
   exact <date>]}}`, with the date filter only when the row's `date` is a strict ISO-8601
   date or date-time. It never carries the title. It may return more than one record, all
   at that URL and including the hit's own: compare the returned rows' title and date with
   the hit. Before / after for a judgments hit:
   `"lookup": {"tool": "fetch", "arguments": {…, "url": "https://www.elitigation.sg/gd/s/2026_SGHC_1"}}` →
   `"lookup": {"tool": "fetch", "arguments": {…}, "if_ambiguous": {"tool": "query_table",
   "arguments": {…, "filters": [{"column": "source_url", …}, {"column": "decision_date",
   …}]}}}`. No frozen golden changes (none fetches an ambiguous URL).
9. **The citation guard reads the fields the caller receives** (review 2, R04). Before, a row
   whose locator column was hidden or absent from the public schema, but which upstream
   returned anyway, passed the guard and was cited without it (`"PDPC guidance: … — "`).
   After, `query_table` and `fetch` check the locator among the public field values the
   `_citation` is rendered from, and fail such a row with `upstream_unavailable`.
10. **A passage is cited only with its parent's stored URL** (review 2, R01). Before, a parent
    row with an ID but a NULL URL produced `"<the caller's filter value> at [7]"`, and a
    parent at a different URL was accepted and cached. After, the join validates the parent
    row (see the PDPC guidance entry below) and the passage cites the URL the parent stores;
    the caller's spelling of it never appears.
11. **Optional: newsroom hits ordered newest first in the ranked modes, with no `_score`**
    (second review, R09). Off by default, so nothing changes unless the operator sets
    `SEARCH_WITHHELD_TABLE_ORDER=date`. Applies to the same eight feeds, in `bm25` and
    `bm25_rrf` only.

    ```text
    search("law reform", databases=["sg-gov-newsrooms"]), bm25, two title matches in mlaw_news
    default (bm25): ordered by BM25 (which moves with the length of each withheld summary)
            {"title": "…", "date": "2025-03-02", "_score": -4.89, …}
            {"title": "…", "date": "2026-01-05", "_score": -4.11, …}
    with SEARCH_WITHHELD_TABLE_ORDER=date: ordered by published_date, newest first, then title, then URL
            {"title": "…", "date": "2026-01-05", "_score": null, …}
            {"title": "…", "date": "2025-03-02", "_score": null, …}
    ```

    Which releases match, `total_hits` and per-target `hits` do not change. Callers that
    sorted or thresholded on `_score` must treat `null` as "no relevance score" for these
    rows; in `bm25_rrf` a feed's `_fused_score` is `1 / (60 + position)` in that date order.
    When feeds are interleaved with other sources, a feed's first slot goes to its newest
    title match rather than its best-scoring one. The `search` tool description still says
    "BM25 scoring within each source table"; for these eight feeds that is no longer so.

### Changed — One deadline per tool call, whole-search admission, cancel and drain (PERF-1)

Until now only the search fan-out had a time budget (2.0 s). Search discovery, the
direct tools and every wait for an upstream slot had none, and under a burst every
search received a few slots each, so they all ran out of time together.

- **One end-to-end deadline per tool call**, set once by a new innermost-but-one
  middleware (`DeadlineMiddleware`, beneath error enrichment) and carried in a
  contextvar (`core/deadline.py`). Admission waits, slot waits, metadata reads, every
  upstream attempt and retry back-off, dispatch and merge all happen inside it; inner
  budgets are `min(configured, time left)`. Defaults: `search` 13.1 s (discovery 10 s +
  dispatch 3.0 s + 0.1 s merge reserve — about 3.1 s with warm metadata),
  `list_tables` / `describe_table` / `query_table` / `fetch` 12 s, `list_databases`
  13 s. All are environment knobs (`.env.example`, README "Request deadlines and
  search admission").
- **Whole-search admission.** A search takes one permit per target it will dispatch,
  out of as many permits as the search share has slots (47 by default), before it
  dispatches anything; searches are admitted in arrival order. An admitted search
  finds a slot for every target at once, and each permit is given back as soon as its
  target has finished (one slow table keeps one permit, not the search's whole share).
  A search that cannot be admitted in time
  fails with `upstream_unavailable: search capacity is busy; retry later` — as soon
  as the queue ahead of it, at the pace searches are finishing right now, is longer
  than the time it has. Direct lookups take no admission and keep their reserve; the
  FTS warmer yields while a search is waiting for admission.
  When a waiting search is refused, the search behind it starts at once if its
  permits are free (review fix: it used to wait out its budget beside an idle permit).
  A waiting search that can still be served is never overtaken.
- **One wave.** `SEARCH_FAN_OUT_CONCURRENCY` now defaults to the plan cap (32, was
  10): admission already limits each search to its own targets, so a search of more
  than 10 targets no longer needs two or three rounds on an idle server.
- **Discovery in parallel, inside a budget.** The database summaries a search needs
  are read concurrently (they were read one after another), for at most
  `SEARCH_DISCOVERY_TIMEOUT_S`. A database still missing is skipped
  (`metadata_unavailable`) and the rest of the search runs.
- **A database-summary refresh outlives the caller that started it.** It runs in its
  own task under its own 12 s ceiling, so a caller that gives up does not cancel the
  read every other caller is waiting for (otherwise a summary slower than a caller's
  deadline could never be cached). `searchable_tables_for` / `fragment_sources_for`
  now read a missing summary through the cache as well.
- **Retry back-off respects the deadline.** A 502/503 is retried only when the time
  left covers the back-off plus an attempt; otherwise the failure is returned at once.
- **Cancel and drain.** When a deadline runs out or the client disconnects, the call's
  upstream requests are cancelled and every slot and permit is released. A client
  disconnect cancels the tool call on both the 2026-07-28 and the handshake-era
  request paths (tested on the real transport); it is never turned into an error.
- **New log event** `request_budget` (`config.REQUEST_BUDGET_FIELDS`): at most one per
  tool call, only when the call waited for admission (`queued`), was refused (`shed`)
  or ran out of time (`expired`). Durations and counts only. The locked `tool_call`
  fields are unchanged.

Offline evidence (mock upstream, fixed latency per upstream request, warm caches, 50
concurrent searches; complete / partial / errored / refused). Not production numbers.

| 50 searches of all six databases | before | after |
|---|---|---|
| 100 ms, legacy (19 targets) | 48 / 2 / 0 / – | 50 / 0 / 0 / 0 |
| 100 ms, ranked (22 targets) | 0 / 50 / 0 / – | 50 / 0 / 0 / 0 |
| 200 ms, legacy | 0 / 47 / 3 / – | 28 / 0 / 0 / 22 |
| 300 ms, legacy | 0 / 29 / 21 / – | 18 / 0 / 0 / 32 |

| 50 default searches | before | after |
|---|---|---|
| 300 ms, legacy (7 targets) | 40 / 1 / 9 / – | 50 / 0 / 0 / 0 |
| 300 ms, ranked (9 targets) | 31 / 1 / 18 / – | 45 / 0 / 0 / 5 |

One in-scope table slower than the rest (50 searches, 50 ms per request otherwise,
virtual clock, legacy ranking; complete / partial / errored / refused):

| | before | after |
|---|---|---|
| default scope, one table at 0.5 s | 50 / 0 / 0 / – | 50 / 0 / 0 / 0 |
| default scope, one table at 1.5 s | 35 / 15 / 0 / – | 41 / 9 / 0 / 0 |
| default scope, one table hangs | 0 / 47 / 3 / – | 0 / 50 / 0 / 0 |
| all six, one table at 1.5 s | 0 / 50 / 0 / – | 29 / 21 / 0 / 0 |
| all six, one table hangs | 0 / 50 / 0 / – | 0 / 45 / 0 / 5 |

A refused search usually learned so after about one upstream round trip (p95
222–349 ms in the uniform tables, one row 1.3 s), not after its whole budget; behind a
stall of slow targets it is refused only when its wait runs out (2.75 s).

What got worse, measured on the same mock upstream:

- Searches now finish one group after another instead of all together, and a burst of
  identical searches uses capacity in whole searches. In bursts that completed anyway
  the median and the tail are slower: default searches p50 220 → 286 ms at 50 ms,
  421 → 559 ms at 100 ms, 836 → 1061 ms at 200 ms (p95 within 7%); all-six searches
  p95 452 → 595 ms at 20 ms, 1055 → 1333 ms at 50 ms (their median improved,
  388 → 325 ms and 847 → 733 ms).
- The warm worst case for one search call rose from about 2.0 s to 3.1 s (time queued
  for admission is now counted separately from the 2.0 s fan-out budget).
- With one table hung and the widest scope, 5 of 50 searches (8 of 50 ranked) were
  refused after 2.75 s where each used to return a partial answer at 2.0 s.

`scripts/perf/search_load.py` prints the uniform tables (`--virtual` for the
deterministic ones); `tests/test_search_load.py` locks the behaviour in on a virtual
clock.

**Migration notes**

- `query_timeout` is now emitted. `list_tables`, `describe_table`, `query_table` and
  `fetch` fail with `query_timeout: Query timed out` when the call as a whole runs past
  12 s. No previously bounded call changes: a single upstream request that times out
  on its own still fails as before (`upstream_unavailable`); only calls that used to
  wait without limit are cut.
- `search` can fail with two new `upstream_unavailable` messages:
  `… search capacity is busy; retry later` (refused, nothing searched) and
  `… search did not finish in time; retry later` (rare). Both mean: retry later or
  narrow the scope. No new error code.
- Under overload, a search that used to return late with `failed_tables > 0` (targets
  cut by the fan-out budget) may now be refused quickly instead, or complete in full.
- A search whose databases' metadata is slow no longer waits for each database in
  turn; a database missing after `SEARCH_DISCOVERY_TIMEOUT_S` (10 s) is reported as
  skipped. Lower the knob once production summary latency is known.
- A search target that receives a 502/503 with too little time left to retry is
  reported with reason `upstream_error` at once (it used to be cut during the
  back-off and reported as `deadline`).
- `list_databases` is unchanged at its defaults (its probes' 12 s ceiling fires
  first). Operators who lower `LIST_DATABASES_DEADLINE_S` below 12 s get
  `upstream_unavailable: upstream call failed` at that deadline.
- `SEARCH_FAN_OUT_CONCURRENCY` default 10 → 32. Deployments that set it explicitly
  keep their value; setting it below a search's target count brings back multi-round
  dispatch.
- No tool schema, response shape or frozen legacy payload changed.

**Open gates** (not proven offline): production latency percentiles and RSS under this
admission scheme; real connection-pool behaviour; a 30-minute staging soak; whether a
reverse proxy forwards client disconnects (the deadline bounds the call either way);
production database-summary latency (the 10 s discovery budget is deliberately not
tightened to a guess); and the limiter total itself — Datasette's default
`num_sql_threads` is 3 while `UPSTREAM_MAX_CONCURRENCY` defaults to 64, so the queue
may really be upstream. Size the total from the measured upstream before relying on
these numbers.

### Added — Search coverage: what ran, what did not, and why (SRCH-2)

`search` now accounts for every (collection, table, channel) target in scope.
A collection search — and any other search called with the new
`include_coverage=true` — returns a typed `pagination.coverage` block:

```json
{
  "version": 1, "revision": "2026-12-22.1",
  "collections": ["guidance"], "channels": ["record"],
  "query_status": "partial", "limited": false,
  "targets": [
    {"collection": "guidance", "table": "guidance_by_topic", "channel": "record", "status": "completed", "hits": 0},
    {"collection": "guidance", "table": "regulatory_guidance", "channel": "record", "status": "skipped", "reason": "index_missing", "next": "query_table"}
  ]
}
```

- One entry per planned target, built by walking the frozen plan: `completed`
  (with `hits`, `null` when unknown), `skipped` (never dispatched) or `failed`
  (dispatched, no usable answer). A gap has a `reason` and a `next` action
  from closed sets and is never reported as a zero. A passage target is named
  by its public parent table. No index name, passage-table name or upstream
  error text can appear (`docs/envelope.md`).
- `query_status` is `complete` or `partial`; `limited` is true when ranking
  clipped the list, a target has more matches than were fetched, an upstream
  response was capped, or a count is unknown.
- The key is **absent** (not `null`) on every response that did not ask for
  it, in both the structured content and the text block. Only the `search`
  tool's output schema gains the optional property; the other five tools'
  schemas are unchanged.
- One database's metadata failing no longer fails the whole search: that
  database's targets are skipped (`metadata_unavailable`, `retry_later`), the
  rest run, and the response is `partial`.
- New aggregate log event `search_outcomes` (fields locked in
  `config.SEARCH_OUTCOMES_FIELDS`): counts of planned, completed, skipped and
  failed targets and of gaps per reason. Counts only. The `tool_call` event
  is unchanged.

#### Migration notes (legacy-visible corrections)

These change what a call **without** `collections` / `include_coverage`
returns. Response shape is unchanged — no new key, no new null.

1. **`failed_tables` counts skipped targets too.** It is now the number of
   planned search targets that did not complete: failed or timed out (as
   before) **plus** targets skipped before dispatch (no reviewed index, table
   or metadata unavailable). Before, a skipped target was silently left out.

   `search(query="retention", databases=["pdpc"])` with the
   `regulatory_guidance` index missing upstream:

   ```text
   before: "upstream_total_hits": {"pdpc.enforcement_decisions": 4, "pdpc.guidance_by_topic": 1}, "failed_tables": 0
   after:  "upstream_total_hits": {"pdpc.enforcement_decisions": 4, "pdpc.guidance_by_topic": 1}, "failed_tables": 1
   ```

   With every declared table present and indexed — the normal production
   state — the count is unchanged. Clients should keep treating
   `failed_tables > 0` as "incomplete, retry a narrower scope".

2. **A search in which nothing ran is an error, not an empty list.** When no
   planned target completes — including when nothing could be dispatched at
   all — `search` fails with `upstream_unavailable`.

   `search(query="retention", databases=["sg-parliament"])` with the Hansard
   index unavailable:

   ```text
   before: {"data": [], "pagination": {"upstream_total_hits": {}, "failed_tables": 0}}   (a false "no matches")
   after:  error  upstream_unavailable: all search targets failed [request_id: …]
   ```

   The all-failed case already returned this error; the all-skipped case is
   new. When every *dispatched* target answers HTTP 400 the error is still
   `invalid_query`, now also when other targets were skipped.

3. **One database's metadata failure is a partial result, not a failed
   call.** Before, a failed `/{database}.json` read failed the whole search,
   and its text reached the caller unformatted:

   ```text
   before: error  upstream retry exhausted on /sglawwatch.json      (raw upstream failure text)
   after:  rows from the other databases, "failed_tables": 3
           (the sglawwatch targets: 3, or 4 when passage search is on;
            with coverage: skipped / metadata_unavailable / retry_later)
   ```

   If every database in scope fails this way the call fails with the fixed
   `upstream_unavailable: all search targets failed`.

4. **`upstream_total_hits` never reports an unknown count as `0`.** It holds
   completed, publicly named targets with a known count. When upstream
   returns rows but no count (Datasette's own count timed out), the entry is
   now absent instead of `"<db>.<table>": 0`; coverage shows `hits: null` and
   `limited: true`. Passage totals keep their existing key
   (`"<db>.<table>_fragments"`, a public table name).

5. **A malformed upstream answer fails its target** (`upstream_error`)
   instead of aborting the search with an unformatted error — and instead of
   counting as zero hits. A search answer must be an object whose `rows` is
   a list of objects and which is not an upstream error payload
   (`"ok": false` or a non-empty `error`). Only `{"rows": []}` is a zero.

   Both guidance targets answering HTTP 200 with `{"ok": false, "error": "busy"}`:

   ```text
   before: {"data": [], "pagination": {"upstream_total_hits": {"pdpc.guidance_by_topic": 0, "pdpc.regulatory_guidance": 0}, "failed_tables": 0}}
           (with coverage: query_status "complete", two completed targets with hits 0)
   after:  error  upstream_unavailable: all search targets failed [request_id: …]
           (one such target beside a good one: its rows are absent, "failed_tables": 1,
            with coverage: partial, failed / upstream_error / retry_later)
   ```

6. **An impossible hit count is reported as unknown.** A count that is
   negative, not an integer, or smaller than the number of rows the same
   answer returned is treated exactly like a missing count (note 4): the
   rows are kept, the `upstream_total_hits` entry is absent, and coverage
   shows `hits: null` with `limited: true`.

   ```text
   before: "upstream_total_hits": {"pdpc.guidance_by_topic": -1}   (coverage: hits -1, limited false)
   after:  "upstream_total_hits": {}                               (coverage: hits null, limited true)
   ```

   Second review (R06): the same holds when the answer contradicts its own
   count. On the ranked (SQL) paths the count is repeated on every row and
   is now checked on every row, not read from the first: rows that disagree,
   or a row without a valid count, give an unknown count. And a non-empty
   `next` continuation means more results exist: the search is `limited`,
   and a count not larger than the rows returned is not reported.

   ```text
   ranked, two rows reporting 2 and 9:
   before: "upstream_total_hits": {"pdpc.guidance_by_topic": 2}    (coverage: hits 2, limited false)
   after:  "upstream_total_hits": {}                               (coverage: hits null, limited true)
   legacy, two rows, count 2, a continuation token:
   before: "upstream_total_hits": {"pdpc.guidance_by_topic": 2}    (coverage: hits 2, limited false)
   after:  "upstream_total_hits": {}                               (coverage: hits null, limited true)
   ```

7. **Plain `bm25` returns a judgment once when both the judgment and one of
   its passages match.** The round-robin merge used to serve the record hit
   and the passage hit as two rows with the same URL (this was also the
   3171d2f behaviour of `SEARCH_RANKING=bm25`), so the copy could push
   another source out of the limit. A passage hit now folds into its own
   parent record — same database, same table, same URL — before the limit
   is applied; the copy that ranked better in its own list is kept (a tie
   keeps the record). Rows of different tables that share a URL (a judgment
   and a case note) stay separate, as do two rows of one list.
   `upstream_total_hits` is unchanged (record and passage totals are still
   reported separately). `legacy` has no passage lists and `bm25_rrf`
   already fused them; neither changes.

   ```text
   before (bm25, limit=3): case note, judgment, judgment            (a second case note is cut off)
   after  (bm25, limit=3): case note, judgment, second case note
   ```

   Second review (R02): "its own parent record" is decided by the declared
   parent key, not by the URL. Two records of one table can share a URL
   (two `about_singapore_law` chapters on one page): when one matched as a
   record and the other through a passage, the URL fold returned only the
   first, as `complete` and not `limited`. The parent key is now read
   privately on both paths (the record query selects it only where it is
   read: in `bm25` while the table's passage channel is open, in `bm25_rrf`
   while `SEARCH_RRF_SEPARATE_SOURCES` is on) and dropped before the response is
   built; a hit without a usable key is never merged — there is no fallback
   to the URL.

   ```text
   bm25, chapter A matches as a record, chapter B through a passage, one shared URL:
   before: chapter A                       (coverage: complete, limited false)
   after:  chapter A, chapter B            (coverage: complete, limited false)
   ```

8. The `search` tool definition gains the optional input `include_coverage`
   (`boolean`, default `false`) and the optional output property
   `pagination.coverage`; its description explains `failed_tables` and
   coverage. The `search_timing` log event is now also emitted when a search
   fails.

Frozen-contract goldens moved by correction 1 (recorded in
`tests/fixtures/contract/expected_corrections.json`, goldens untouched):
`search_defaults` `failed_tables` 0 → 2 and `search_one_table_failed` 1 → 3,
because the offline harness's `sg-law-cookies` stub holds one of the three
declared case-notes tables.

### Added — Search by collection, with the scope chosen before dispatch (SRCH-1)

`search` takes an optional `collections` argument: 1–9 collection IDs
(`judgments`, `case-notes`, `commentary`, `headlines`, `enforcement`,
`guidance`, `newsrooms`, `hansard`), as an array or a JSON-encoded array
string. `search(query="retention", collections=["guidance", "enforcement"])`
searches PDPC guidance and enforcement decisions in one call and contacts
only the `pdpc` database.

- **One plan, built first.** Every search — default, `databases` or
  `collections` — is turned into a frozen plan of (collection, public table,
  channel) targets from the declared catalog before any upstream request
  (`core/search_plan.py`). Only the databases of the plan are contacted, and
  only its targets are dispatched. A passage target is named by its public
  parent table.
- **Selectors.** No selector, `databases: null` or `databases: []` searches
  the default collections (`zeeker-judgements`, `sglawwatch`,
  `sg-law-cookies`), as before. `databases` searches the searchable
  collections of the listed databases, as before. `collections` searches
  exactly the listed collections. Duplicate IDs are ignored.
- **Rejected before dispatch**, with code `invalid_query` and a fixed message
  that never repeats the caller's input (`docs/errors.md`): an empty
  `collections`, more than 9 IDs, an unknown ID, a query-only collection
  (`citing-cases` — use `query_table`), `collections` together with any
  non-null `databases` (an empty `databases` list included), and a scope of more than 32 table/channel pairs
  (`config.SEARCH_MAX_PLAN_TARGETS`; the plan is never truncated). Today's
  largest scope is 22 pairs, so the cap is reachable only as the catalog
  grows. An unknown database still fails with `unknown_database`.
- **`databases: []` with `collections` is two selectors** (PRD SRCH-1), and
  is rejected like any other pair, also as the JSON string `"[]"`. With
  `collections`, omit `databases` or pass `null`. An empty `databases` on its
  own still means the default scope.
- **A table is searched only through a collection.** A table that upstream
  indexes but no collection lists is never planned, so a new feed cannot join
  a search through index discovery. `Catalog.problems()` now reports a
  searchable table that belongs to no collection.

#### Migration notes

- Calls without `collections` return the same bytes as before (the frozen
  payload and dispatch-count goldens pass unchanged). The `search` input
  schema gains one optional property, `collections`
  (`array of string | null`, default `null`); the tool description and the
  served tool definition change accordingly.
- A duplicate entry in `databases` (for example `["pdpc", "pdpc"]`) used to
  dispatch that database's tables twice and could count a failure twice in
  `failed_tables`. It is now searched once.
### Added — Collection directory: `list_databases(view="collections")` (CAT-2, SRCH-2, PERF-1)

`list_databases` takes four optional arguments: `view` (`databases`, the default, or
`collections`), `q`, `limit` and `cursor`. With none of them the response is byte-for-byte what it
was (the frozen contract goldens are untouched); the served input schema only gained optional
properties, and the tool description gained two sentences about the directory.

`view="collections"` returns one row per reviewed collection straight from `config.CATALOG` with
**zero Datasette requests** (it works with upstream blocked; the live view still reports
`upstream_unavailable`). Each row carries the catalog revision, id, label, purpose, source type,
database, tables, operations (`search` / `query_table` / `fetch`, `"all"` or the tables that offer
them), the search channels this installation can use (declared channels minus `passage` when
the ranking mode cannot run passage search, as in the default no-token `legacy` mode; a
record-only row says so in `limitations`), default
search membership, limitations, attribution, the reviewed **index** license (never a grant over
source text; the newsrooms conflict is surfaced), lookup hints, aliases, `availability:
"unchecked"`, `basis: "declared"`, `evidence_date` (the reviewed schema snapshot date,
`config.CATALOG_EVIDENCE_DATE`), `source_freshness: "unknown"` and a `_citation` for the directory
entry. `q` matches id, label and aliases literally and case-insensitively; paging is by `limit`
(1–20, default 10) with an opaque cursor bound to revision, view, normalised `q` and `limit`.
Unsupported views, malformed `q`/`limit` (including a Boolean `limit`, rejected before integer
coercion), and collection-only options on the live view are `invalid_query`; a stale or foreign cursor is `invalid_cursor`. All messages are fixed text.
See `docs/tools.md` and `docs/collections.md`. No new error code, no new dependency.

Migration: none for existing callers. `tests/identity/fixtures/legacy-tools.json` was refreshed for
the changed `list_databases` definition (see its provenance note).

### Changed — Typed publication catalog: only reviewed tables, fields and search channels are public (PUB-1, CAT-1)

What the connector publishes is now declared in one typed catalog
(`config.CATALOG`, types in `core/catalog.py`, revision
`config.CATALOG_REVISION`): each table's permitted fields, default
projection, operations (structured query, record search, passage search,
fetch, parent join), citation, content policy, attribution, source type and
summary origin, grouped into nine collections (`judgments`, `citing-cases`,
`case-notes`, `commentary`, `headlines`, `enforcement`, `guidance`,
`newsrooms`, `hansard`). The legacy lookup maps (`LIGHT_COLUMNS`,
`CITATION_TEMPLATES`, `SEARCH_BM25_WEIGHTS`, `SEARCH_RRF_DISTINCT_WITHIN_LIST`,
…) are derived from it; a test pins every derived map to its previous value
except the corrections listed below. `docs/collections.md` is generated from
the catalog.

One resolver (`core.config_lookup.public_surface`) decides what is public:
**declared ∩ present and visible upstream**, minus the withheld lists. Every
tool uses it — `list_databases` counts, `list_tables`, `describe_table`,
`query_table` (columns, filters, sorts, default projection, parent join),
`fetch`, citations, search targets and the FTS warmer.

- **Closed by default.** A table or column upstream adds is not public until
  it is declared. An undeclared table fails exactly like a nonexistent one
  (`unknown_table`, same bytes); an undeclared column fails like a
  nonexistent one (`unknown_column`). Names are matched exactly: a
  differently-cased upstream table is simply undeclared.
- **Search channels are confined to their index.** A record or passage
  channel opens only when its FTS index exists upstream and indexes nothing
  but the declared search fields; an index holding any other column blocks
  that channel only (structured query and fetch stay open).
- **Search preview overrides follow the same restrictions.** A table's
  reviewed preview mapping (`RecordSearch.preview`) is checked against the
  resolved public columns and the heavy-field policy before use. An
  unavailable optional field (`date`, `summary`) is suppressed to null; an
  unavailable `title` or `url` locator means the table is not searched.
  Before, an override was taken verbatim, so a hidden `page_url` on a
  guidance table was still selected and returned in `url`. Hidden and
  nonexistent columns behave identically, with the same upstream requests.
  Visible in legacy mode too: the `sg-law-cookies.judgment_issues` preview
  maps `summary` to `holding`, a heavy field, so its search hits now carry
  `summary: null` in every ranking mode (before: the holding text). The
  issue is still searched and cited (`title` = `question`, `url` =
  `source_url`); no other route changes.
- **Search citation inputs follow them too (second review, R10).** Search
  names a column upstream (a SQL select list or a table-API `_col`) only
  if it is one of the table's resolved public columns. A citation input
  that is hidden or absent upstream is left out of the request and of the
  citation; before, it was still requested (and dropped from the response),
  so a column disappearing upstream failed the whole target. A declared
  citation locator that is not public closes the table's search channels
  before dispatch. Record, passage and index-warmer queries, all three
  ranking modes; hidden and nonexistent send the same requests. Responses
  are unchanged while every citation input is public.
- **Operations follow upstream.** If upstream hides or drops a declared
  field, the operations that need it close: `fetch` when the URL column
  goes, the fragment parent join when a join key, the parent URL or the
  order column goes, a search channel when its link or index goes.
- **Withdrawn direct routes** (review status `withdrawn`).
  `pdpc.guidance_by_topic_fragments` and
  `pdpc.regulatory_guidance_fragments` (a direct read returned a
  timestamp-only `_citation`) and `sglawwatch.commentaries_fragments` have
  no reviewed text policy or parent join; reopening them awaits data-steward
  review. `sg-law-cookies.unresolved_terms` has no record locator, so no
  citation. All four are withheld from every tool.
- **Each operation needs its own grant.** `describe_table` and `query_table`
  need the structured-query grant; a table public only for search or fetch
  fails them like a nonexistent table (same error, same upstream requests)
  and is not listed by `list_tables` or counted in `table_count`. Every
  current table has the grant, so no output changes.
- **No stale visibility.** `DatabaseSummaryCache` no longer serves an
  expired `/{db}.json` summary — not to callers waiting on a refresh, not
  after a failed refresh. The summary decides visibility, so a stale copy
  could keep open what upstream has closed. `MetadataCache` (descriptions,
  licenses) is not a visibility input.
- **Private drift reporting.** A successful summary refresh that finds drift
  logs one `catalog_drift` event per change of drift fingerprint: database,
  catalog revision, six counts and a fingerprint (`CATALOG_DRIFT_FIELDS`) —
  never a name. A declared table (or a passage backing table) that
  upstream marks hidden counts as missing: access is already closed, and the
  check says so. The internal join keys a route reads (the parent key and the
  fragment link of every parent join and passage route) are checked too and
  count under `missing_columns`: removing one closes passage search and the
  parent join, and the check now says so. `scripts/catalog_drift.py` (read-only, anonymous) prints
  per-kind counts and the fingerprint and exits non-zero on drift; the
  names are listed only with the local `--show-names` flag, which is
  refused when `GITHUB_ACTIONS` or `CI` is set (the job log is public).
  `.github/workflows/catalog-drift.yml` runs it daily when the `CATALOG_DRIFT_ENABLED` repository variable is
  `true`, or on manual dispatch. It is not part of normal CI.
- **Malformed column types take the fallback.** A `_zeeker_schemas.json`
  body whose `column_definitions` is not a map of column name to type string
  (for example the JSON text `[]`, a list of pairs, a non-string type, `null`
  or a JSON string of JSON) is now a failed read: `describe_table` and
  `query_table` answer with the fallback types (`config.COLUMN_TYPES`, else
  `TEXT`) instead of an unmapped tool error. Likewise a `/-/metadata.json`
  whose databases, tables, descriptions or licences have the wrong type is a
  failed refresh (previous document, else the config descriptions and
  licences) instead of being kept for the metadata TTL.
- **Reviews.** Every declaration carries a review status: `grandfathered`
  (public at 3171d2f), `pending` (only the PDPC guidance search opening,
  served in its metadata-only safe form) or `withdrawn`. No reviewer is
  recorded yet.
- **Licences.** Attribution is declared per table; a table may declare its
  own licence (none does yet, so every table inherits its database's and the
  served `_license` is unchanged). `sg-gov-newsrooms` is flagged
  `conflicting` in the catalog pending review; its output is unchanged by this
  entry (EVID-1, above, then serves the non-granting fallback licence).

**Migration notes.**

- `query_table`, `describe_table` and `fetch` on the four withdrawn tables
  now return `unknown_table`. There is no public alternative yet for the
  fragment tables (they await review); for `unresolved_terms` there is none
  planned.
- `list_databases` `table_count` drops by one per withdrawn table present
  upstream (`pdpc` −2, `sglawwatch` −1, `sg-law-cookies` −1) and never counts
  an undeclared table.
- `query_table` without `columns` returns the table's declared default
  projection. The old fallback ("every visible field that is not heavy",
  used when a table had no declared projection) is removed; every public
  table has a declared projection, so no current table's default output
  changes.
- `describe_table` / `list_tables` fall back to a declared description for
  `zeeker-judgements.judgments`, `sglawwatch.about_singapore_law`,
  `sglawwatch.headlines` and the eight newsroom feeds when upstream metadata
  has none (before, the description was empty).
- If upstream becomes unreachable for longer than the summary TTL
  (`DATABASE_SUMMARY_TTL_SECONDS`), discovery and lookups now return
  `upstream_unavailable` instead of answering from the expired summary.
- The frozen 3171d2f contract goldens replay unchanged: no entry in
  `tests/fixtures/contract/expected_corrections.json`.

### Fixed — Both prompts failed on `prompts/get`; prompt errors echoed the query and the rendered text

`search_judgements` and `search_cookies` listed correctly but every `prompts/get`
failed with JSON-RPC -32603 in production: the handlers returned `list[dict]`,
which the FastMCP 4.2 renderer rejects, and the error message carried the
rendered instructions and the caller's input. The old tests only inspected the
Python return value, so they never saw it.

- Both handlers now return a plain `str` (one user message). Names and the single
  required `query` argument are unchanged.
- The maintained instructions are module constants placed FIRST; the user's text
  comes LAST, verbatim, after a marker line that labels it as data. Nothing
  follows it, so a hostile query cannot close a delimiter or alter the
  instructions.
- `search_judgements` advice corrected: an exact neutral citation goes first to
  `query_table` with an `exact` filter on `citation`; a `contains` match is only a
  candidate for inspection (show several candidates, or say the lookup is
  unresolved); the default drill-down asks for metadata and `source_url` only,
  and the full judgment text (`content_text`) is an explicit opt-in that is
  `process-only` under the table's content policy. `search_cookies` now says
  cookies are derived summaries, not the court's words.
- `search_cookies` no longer tells the caller to `fetch` a cookie or judgment by
  `source_url`: neither table declares the URL unique and `fetch` returns only the
  first match. It now says to use the search hit's `lookup` when it has one, else an
  `exact` `query_table` filter on `source_url`, and on either route (a cookie's `lookup`
  is itself that filter) to compare `headline` / `citation` before relying on a row.
- Prompt errors are fixed literals plus `[request_id: ...]`
  (`ErrorEnrichmentMiddleware.on_get_prompt`): `invalid_query: Missing or invalid
  prompt arguments`, `invalid_query: Unknown prompt`, and `Prompt could not be
  rendered` for a handler fault (no catalog code; the catalog stays at 11). No
  query, prompt name, rendered text or traceback is returned. A non-string
  argument value is still rejected first by the MCP SDK as `Invalid request
  parameters` (fixed, but no request ID in the message). All shapes are in
  `docs/errors.md` under "Prompt errors". FastMCP's own
  stdlib log records for prompt rendering are redacted (no traceback, no raw
  `arguments` debug line).
- Tests now go through the protocol: in-memory client tests and real-transport
  tests on the legacy `initialize` path and the 2026-07-28 stateless path, plus a
  test that `prompts/get` / `prompts/list` share the per-IP rate-limit bucket.

Migration: none for tool callers. A client that previously (incorrectly) saw
-32603 on `prompts/get` now receives one `user` message.

### Fixed — PDPC guidance was unsearchable and uncitable (EVID-1)

`search(query='"Deemed Consent Checklist"', databases=["pdpc"])` returned zero
rows and zero failures: both guidance tables (`pdpc.guidance_by_topic`,
`pdpc.regulatory_guidance`) use `page_url`, which is not a default preview URL
candidate, so they were dropped before dispatch. `query_table` on them returned
a `_citation` holding only the retrieval timestamp (all 125 rows).

- Both tables now have an explicit search preview (`url` = `page_url`, `date` =
  `published_date`), citation template (`PDPC guidance: <title>
  (<published_date>) — <page_url>`, `PDPC regulatory guidance: …`), light
  projection (`title`, `topic`, `published_date`, `page_url`, `pdf_url`),
  table description and column descriptions. A missing `pdf_url` never
  affects the citation; a blank date drops its segment.
- Narrow projections (`columns=["title"]`) return only the requested fields
  plus a usable `_citation`; citation inputs are fetched internally.
- A guidance row without a `page_url` is never emitted with a locator-less
  citation: `query_table` fails with `upstream_unavailable`, and the search
  target fails (counted in `failed_tables`). The mechanism
  (`config.CITATION_LOCATOR_COLUMNS`) is declared for the two guidance tables
  only.
- The locator must be a usable link, not merely non-blank: a string that
  starts with `http://` or `https://` (any case) and has a host with no
  whitespace. A placeholder (`unavailable`), a relative link, a host-less
  value or a non-string fails the call or the search target exactly as a
  blank locator does. Path, query and fragment are not inspected (a space in
  the path is accepted) and the value is emitted as stored. The authority
  must also be well formed (review 2, R18): when a `:` follows the host the
  port must be digits in 1–65535, so `:99999`, `:abc`, an empty `:` and `:0`
  are unusable, as is a malformed host (`exa..mple`, a bad IPv6 literal).
  Upper-case schemes, userinfo, IPv6 literals with a port and spaces in the
  path stay usable.
  The whole value must also be one printable line (found in verification of
  review 2): a control character, a line or paragraph break, an invisible
  format character (zero-width, bidirectional override) or any whitespace
  other than a plain space makes it unusable, wherever it sits. No link in
  the public data has one (20 tables read in full on 23 December 2026).
- The fragment parent join trusts a parent row only when it has a usable
  stored ID (a non-blank string or an integer) and a usable stored locator
  that is the URL requested (review 2, R01). A parent row with a missing,
  blank or wrong-type ID, or a NULL, unusable or different URL, now fails
  with `upstream_unavailable: upstream call failed` and is not cached, so a
  corrected upstream is read on the next call; before, a missing ID was
  cached as "no such parent" for the TTL. A negative answer is cached only
  for the exact string looked up (a variant spelling that matched nothing no
  longer hides the stored parent), and a parent URL that matched no parent
  returns an empty page instead of reading the fragment table unfiltered
  (a `cursor` that does not decode for the request is still
  `invalid_cursor`, as before).
  The parent answer's match count is checked in the same step: a
  `filtered_table_rows_count` that is not a non-negative integer or null is
  also `upstream_unavailable` and nothing is cached. Before, a count `int()`
  cannot parse (text, a list, an object) failed as `Tool call failed` after
  the parent had been cached, so the next call was served from that answer;
  a numeric string, a fraction, a boolean or a negative count was coerced
  and accepted, and is now `upstream_unavailable` too.
- `query_table` on `citation_principles` never returns a `key_principle`
  without both its `source` and its `caution` (review 2, R07): if either
  column is not public, or a returned row has it missing, blank or not text, the call
  fails with `upstream_unavailable: upstream call failed`.
- An HTTP 200 that is not a table answer — an upstream error payload
  (`"ok": false` or an `error`), or a missing, null or wrong-shaped `rows` —
  is an upstream failure on `query_table`, `fetch` and the fragment parent
  join: `upstream_unavailable: upstream call failed`. Before, `query_table`
  returned an empty page, `fetch` returned `not_found`, and the parent join
  answered (and cached for the TTL) "no such parent". `{"rows": []}` is still
  an empty page / `not_found`.
- An empty answer that contradicts itself is an upstream failure on the
  fragment parent join and on `fetch` (third review): zero rows together with
  a positive `filtered_table_rows_count`, a continuation token (`next`), the
  truncation flag, or a count that is not a non-negative integer or null is
  `upstream_unavailable: upstream call failed`. Before, the parent join
  cached "no such parent" for the TTL and `fetch` returned `not_found`, so a
  recovered upstream was not read again and a caller was told the record does
  not exist. Zero rows with a zero, null or absent count, no token and no
  truncation is still a genuine miss (a null count is Datasette's own count
  query timing out). `query_table` applies the same rule to a
  first page only (found in verification): with no cursor sent, no
  continuation token and no truncation, the rows returned are handed to the
  caller as the whole answer, so a row count above them is
  `upstream_unavailable` (the server logs `query_table_inconsistent_answer`
  with the database and table only). This is the route `fetch`'s ambiguity
  error names. A page that carries a token or `truncated: true` reaches the
  caller as before, and on a continuation page zero rows with a positive count
  is still an ordinary last page. `next_url` without `next` counts as a
  continuation token on all three paths. In 12 filtered first-page reads of
  the public tables on 23 December every count equalled the rows returned.
- `bm25_rrf` fusion no longer collapses two rows of the same guidance table
  that share a URL (`config.SEARCH_RRF_DISTINCT_WITHIN_LIST`). Every other
  table fuses exactly as before — e.g. several matching issues of one
  judgment in `sg-law-cookies.judgment_issues` still collapse into one row —
  and fusion across lists (passage → parent) is unchanged.
- Not widened pending data-steward review of the guidance text policy:
  guidance `summary` is left out of the default projection and search
  preview (`summary: null`) but is NOT withheld — an explicit
  `columns=["summary"]` still returns it, as before; guidance
  `match_context` is always null; the two guidance passage routes
  (`*_fragments`) stay out of search and the FTS warmer, and — corrected by
  the publication catalog entry above — are now withdrawn from direct
  `query_table` too (a direct read returned a timestamp-only `_citation`);
  and `fetch` on the guidance tables still returns
  `unsupported_table_for_fetch`.

**Migration notes.**

- `search(databases=["pdpc"])` now returns guidance rows alongside enforcement
  decisions, and `pagination.upstream_total_hits` gains the keys
  `pdpc.guidance_by_topic` and `pdpc.regulatory_guidance`. Callers that
  assumed every pdpc row was an enforcement decision should check `table`.
- `query_table` on either guidance table without `columns` now returns the
  light set above instead of every visible column: `summary` and
  `imported_on` are no longer in the default projection (request them in
  `columns` if needed).
- Guidance `_citation` values change from a bare retrieval timestamp to a
  full citation.

### Changed — One process-wide bound on upstream work, with capacity reserved for direct lookups (PERF-1)

Each search used its own `Semaphore(10)`, and nothing bounded the process as a
whole. With 50 concurrent searches, a fan-out could put 500 requests in flight at
once (measured offline with a mock transport) against a 150-connection pool. Pool
exhaustion could then surface as `PoolTimeout` failures. The last soak recorded
none, but nothing prevented them.

- **One limiter for every upstream request.** It lives in the lifespan httpx client
  (`LimitedAsyncClient.send`). That covers `DatasetteClient`, the direct
  `MetadataCache` read, discovery probes, parent-PK lookups, fragment joins,
  table and passage searches, and the FTS warmer. A slot is held through the
  response-body read. Each retry attempt takes its own slot, so the D-16 back-off
  sleep holds none. A static test stops any other module from building its own
  httpx client.
- **Work classes with reserved capacity.** `list_tables`, `describe_table`,
  `query_table` and `fetch` run as *direct*. Direct requests may use any free slot,
  and `UPSTREAM_DIRECT_RESERVED` (default: a quarter of the total, 16 of 64) is theirs
  alone. Search, and
  anything that does not declare a class (including `list_databases`), shares the
  rest. The FTS warmer is *background*: it holds at most `UPSTREAM_BACKGROUND_MAX`
  (default 1) slots, never waits, and skips a pass while user requests are queued.
  Single-flight metadata cache refreshes run as direct, so a direct lookup never
  waits behind a refresh queued in the search share.
- **No fast failure.** The limiter never rejects user work. A queued request waits
  inside its caller's existing budget, and a search target still queued when
  `SEARCH_FAN_OUT_TIMEOUT_S` expires is reported in `failed_tables` (WR-260829),
  never as zero hits.
- **Pool sized from the limiter.** `max_connections` is the limiter total plus a
  headroom of 8, and keepalive matches the total. Our own load therefore cannot
  queue on the pool.
- **New knobs**, documented in `.env.example`, `docker-compose.yml` and the README
  "Upstream concurrency" section: `UPSTREAM_MAX_CONCURRENCY`,
  `UPSTREAM_DIRECT_RESERVED`, `UPSTREAM_BACKGROUND_MAX` and
  `SEARCH_FAN_OUT_CONCURRENCY`.
- **New log event.** `upstream_admission` (`config.UPSTREAM_ADMISSION_FIELDS`) is
  logged at most once per tool call, and only when that call queued for a slot. It
  carries aggregate counts only. The locked `tool_call` fields are unchanged.
- No response shape, tool schema or error code changes. The warmer's internal pass
  map can now contain `"skipped:busy"` and `{"status": "skipped_busy"}`.

### Fixed — IPv6 clients could share a rate-limit bucket

The rate limiter read the client address from `X-Forwarded-For` by treating
any entry containing a colon as `host:port` and cutting it at the last colon.
An unbracketed IPv6 address such as `2001:db8::b` was therefore keyed as
`2001:db8:`, so IPv6 clients that differ only in the last group shared one
bucket and one client's requests counted against another's. Entries are now
identified with `ipaddress`: a port is removed only from `v4:port` and
`[v6]:port`, and an IPv6 address is kept whole.

A valid address is also keyed in one canonical spelling (lower case,
compressed; an IPv4-mapped IPv6 address as its IPv4 address), so the same
client cannot land in two buckets because a proxy wrote it differently. The
request logger now parses the entry the same way, so `ip_prefix` is the real
network prefix for `v4:port` and `[v6]:port` entries where it used to be
`_invalid`. Limits, the 429 body and `/healthz` are unchanged, and logs still
carry only the truncated prefix.

### Fixed — GET /mcp/ status probe 405'd on Starlette 1.10; status body advertised the stale 2025-06-18 protocol

The lightweight GET /mcp/ status JSON (for clients that probe the endpoint
before POSTing) never fired after the fastmcp 4.2.6 / mcp SDK 2.3.0 / starlette
1.10.0 migration: Starlette 1.10's `Mount` no longer rewrites `scope["path"]`
to the remaining path, so `mcp_wrapper`'s equality check against `"/"` was dead
code and every GET fell through to the FastMCP app's 405. The wrapper now
derives the mount-relative path from `scope["root_path"]` (works on both the
old and new Starlette layouts).

The status body itself still advertised `"protocol":"2025-06-18"` with a
stale "FastMCP 3.4.x still negotiates..." comment. Verified behavior on the
new stack (2026-07-28-verification run): `server/discover` on the 2026-07-28
stateless path returns HTTP 200 with `supportedVersions: ["2026-07-28"]` and
`serverInfo.name = "zeeker"` in `result._meta`; legacy `initialize` clients
negotiate 2025-06-18 or 2025-11-25 as requested, and a 2026-07-28 version
inside `initialize` clamps down to 2025-11-25. The body now advertises
`"protocol":"2026-07-28"` and README.md / docs/index.md transport claims were
updated to match. Regression tests in `tests/test_protocol_versions.py` lock
each protocol version's negotiation result, the `server/discover` behavior,
tool-list identity across versions, `serverInfo.name == "zeeker"`, and the
corrected status body.

### Changed — Operational tables withheld; search scope description generated from config (CAT-1, SRCH-1)

- **Withdrawn pending review:** `_zeeker_provenance` and
  `_pdpc_detail_backfill` (pipeline provenance and backfill bookkeeping) are
  now withheld from every public path in every database — `list_databases`
  counts, `list_tables`, `describe_table`, `query_table` (including filters
  and sorts), `fetch`, search discovery, passage search and the FTS warmer.
  A request naming either table gets the same `unknown_table` error as a
  table that does not exist. The mechanism is a `"*"` entry in
  `config.HIDDEN_TABLES`, read only through
  `core.config_lookup.hidden_tables_for`, so a database cannot be missed.
- **Search description:** the default-scope and specialist-database
  sentences of the `search` description and of its `databases` parameter
  are now generated from `SEARCH_DEFAULT_DATABASES`, `ALLOWED_DATABASES` and
  `SEARCH_DATABASE_BLURBS`. `sg-parliament` (explicit-only) was missing and
  is now listed, with the Open Hansard attribution. The description also
  says that `pagination.failed_tables > 0` means the results are incomplete
  and the caller should retry with a narrower `databases` scope.

**Migration notes.**

- The two tables are withdrawn with no safe public alternative yet; it
  depends on a data-steward review of their audience. Callers that read
  them now get `unknown_table`.
- `list_databases` `table_count` drops by the number of these tables that
  exist upstream in that database (`pdpc` lists `_pdpc_detail_backfill`;
  `_zeeker_provenance` was reported by an earlier discovery run and is
  withheld wherever it appears).
- The `search` tool description and `databases` parameter description
  changed text (the served contract fixture
  `tests/identity/fixtures/legacy-tools.json` was refreshed for these two
  fields only). Schemas and annotations are unchanged.
- Older clients that ignore `failed_tables` should treat `failed_tables > 0`
  as an incomplete result and retry with a narrower scope.

### Fixed — Search returned no results for any query that actually matched

`search()` was returning `data: []` with every `upstream_total_hits` entry at
zero, while the same terms matched real rows through Datasette directly. A
scoped search whose targets all had hits (e.g.
`search(query="data", databases=["pdpc"])`) was rejected outright as
`invalid_query: query syntax not supported`.

- **Root cause**: SQLite FTS5 auxiliary functions (`bm25`, `snippet`,
  `highlight`) are only callable while the fts5 cursor sits on the matched
  row. `build_bm25_sql` called `bm25(...)` in the same SELECT as
  `count(*) OVER ()`, and `build_maxp_sql` wrapped it in `MIN(...)`. Both
  force SQLite to buffer/sort rows first, tearing down that context and
  raising `unable to use function bm25 in the requested context` — HTTP 400
  from Datasette.
- **Why it looked healthy**: the failure is data-dependent. A query matching
  nothing never invokes `bm25`, so zero-hit tables returned a clean 200 while
  every table that had hits returned a 400. The envelope reported honest
  zeroes for the former and counted the latter in `failed_tables`; when ALL
  targets had hits, the all-400 → `invalid_query` promotion (D4-09 case (c))
  fired and a single common word was reported as bad syntax.
- **Fix**: both SQL builders now isolate `bm25()` in an innermost `_hits`
  SELECT that contains no window function, no aggregate, and no join, with
  `LIMIT -1` to block subquery flattening. Ranking, the full-match-set
  `count(*) OVER ()` total, and the join back to the content table all happen
  at outer levels. Only the top-`limit` rowids reach the content-table join,
  so the largest corpus materializes far less than before.
- **Regression cover**: `tests/core/test_search_sql_executes.py` runs the
  emitted SQL against a real SQLite FTS5 index for every configured searchable
  table and fragment source, asserting non-empty results for a matching term
  (and clean-empty for a non-matching one). The previous builder tests
  asserted on SQL substrings only and passed throughout the outage.
  `tests/test_live_golden_path.py` gains a live cross-check that fails only
  when MCP and Datasette disagree about whether a term matches.

### Fixed — Timed-out search targets were reported as zero hits

`zeeker-judgements.judgments` — the largest table (10,804 rows) and the most
relevant for most queries — never appeared in `upstream_total_hits`, with
`failed_tables: 0`, making "we never heard back" indistinguishable from
"upstream said zero".

- The 0.8 s fan-out budget was cancelling it, and cancelled tasks contributed
  nothing to the failure accounting by design.
- `fan_out_search` now reconciles cancelled targets after the budget expires:
  they stay absent from `upstream_total_hits` and are counted in
  `failed_tables` with a `None` status, so a timeout can never be misread as
  an FTS5 syntax error by the all-400 promotion. A
  `search_fan_out_budget_exceeded` warning is logged with the cancelled count.
- The budget moved to `config.SEARCH_FAN_OUT_TIMEOUT_S` (default 2.0 s,
  overridable via the `SEARCH_FAN_OUT_TIMEOUT_S` env var) so it is tunable
  without a code change.

### Changed — `search` query parameter description

The parameter claimed queries were "FTS5 phrase-wrapped server-side", which
stopped being true when issue #12 introduced term-level escaping. It now
states the actual contract: terms are AND-ed with adjacency not required, a
double-quoted query is an exact phrase, and FTS5 operators are escaped and
matched literally.

### Changed — Stateless MCP spec migration (partial)

Adopted the July 28, 2026 MCP spec revision in substance. The server was
already stateless (`stateless_http=True`, no session store, self-contained
qhash pagination cursors, TTL caches only); this release formalizes the
transition while maintaining full backwards compatibility with legacy clients.

- **Dependency bump**: `fastmcp` 3.2.4 → 3.4.7. All 579 tests pass. The
  middleware API (`Middleware`, `MiddlewareContext`, `add_middleware` FIFO
  ordering) and `http_app(path="/", stateless_http=True)` construction are
  unchanged. The FastMCP 4.x bump (which carries formal July-2026 spec
  support) is gated on its stable release — currently `4.0.0b2` on PyPI.
- **Session metric**: `SessionLogMiddleware` now emits two events:
  - `session_start` — on every MCP `initialize` handshake (legacy clients,
    unchanged from #5)
  - `first_request` — on the first non-`initialize` MCP request (new-spec
    clients that skip the handshake per the July 2026 revision)
  - `FIRST_REQUEST_FIELDS` locked field set added to `config.py`
- **Protocol string**: GET `/mcp/` status body now includes `"stateless":true`
  alongside the existing `"protocol":"2025-06-18"` advertisement
- **CORS headers**: `mcp-session-id` and `mcp-protocol-version` kept in the
  allow-list for legacy clients; removal note added with target date 2027-01
- **Documentation**: README "Stable server identifier" section rewritten for
  the new discovery mechanism; CLAUDE.md notes the targeted spec version and
  legacy-client compatibility stance

### Compatibility

- Old clients (pre-2026 spec): `initialize` handshake works as before;
  `session_start` events emitted
- New clients (July 2026 spec): no handshake needed; `first_request` events
  emitted on first tool call
- Container restart mid-conversation: no impact (stateless by construction
  since commit 4ce06d5; spec-guaranteed under the new revision)