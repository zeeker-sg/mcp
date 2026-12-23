# Legacy MCP tool fixture

`legacy-tools.json` records the six tool definitions served by the MCP server.
The capture uses MCP `initialize` and `tools/list` over Streamable HTTP. It
sorts definitions by name and sorts JSON keys to make changes easy to review.

## Provenance

- Originally captured from the pristine pre-registry baseline at
  `36814fc5c35d4d169c613f7d875112f0d0b8668f` (fastmcp 3.4 era), proving the
  registry increment changed nothing in the served contract. That capture is
  preserved in git history.
- Refreshed for the fastmcp 4 migration (`~=4.2`, mcp SDK v2): the
  pristine-baseline checkout can no longer run under the fastmcp 4 venv (the
  baseline imports `fastmcp.tools.tool`, removed in fastmcp 4), so the fixture
  is now captured from the migrated checkout itself. The refresh diff against
  the 3.4-era capture was reviewed and contains only framework-shape changes:
  snake_case `model_dump` keys (`inputSchema` → `input_schema`, hint keys) and
  tool-level `title` auto-derived from the tool name. Descriptions, schemas and
  annotation values are unchanged.

- Refreshed for CAT-1/SRCH-1: only the `search` tool description and its
  `databases` parameter description changed (scope sentences generated from
  config, `sg-parliament` listed, `failed_tables` guidance). Captured
  in-process with the same `Client(mcp).list_tools()` call the boundary test
  uses, because the loopback capture cannot bind a port in the agent
  sandbox. Schemas and annotations are unchanged.

- Refreshed for CAT-2 (collection directory): only the `list_databases` tool
  changed — its description gained the `view="collections"` explanation and its
  input schema gained four optional properties (`view`, default `"databases"`;
  `q`, `limit` and `cursor`; none required). The six tool names, every other
  definition, the output schemas and all annotations are unchanged. Captured
  in-process with the same `Client(mcp).list_tools()` call the boundary test
  uses (sorted by name, `sort_keys=True`, `indent=2`, ASCII escapes), because
  the loopback capture cannot bind a port in the agent sandbox.
- Refreshed for SRCH-1 (collection scopes): only the `search` tool changed —
  its description (a sentence on `collections`; the discovery sentence now
  says reviewed tables are searched) and one added optional input property,
  `collections` (`array of string | null`, default `null`). Every other tool,
  every existing property, the output schemas and the annotations are
  unchanged (the diff against the previous fixture is exactly
  `/5/description` changed and `/5/input_schema/properties/collections`
  added). Captured in-process with the same `Client(mcp).list_tools()` call
  the boundary test uses, for the same reason as the previous refresh.
- Refreshed for the SRCH-1 review fix (empty `databases` with `collections`
  is two selectors): only the `search` tool's `collections` property
  description changed — "(an empty `databases` list counts as omitted)" became
  ": with `collections`, omit `databases` or pass null". Nothing else differs.
  Captured with `scripts/capture_legacy_tools.py` (loopback, run outside the
  agent sandbox).

- Refreshed for SRCH-2 (search coverage): again only the `search` tool
  changed — its description (the `failed_tables` sentence now covers targets
  that could not be searched and names `pagination.coverage`), one added
  optional input property `include_coverage` (`boolean`, default `false`),
  and one added optional output property `pagination.coverage`. The other
  five tools are byte-identical: coverage lives on a search-only pagination
  model, so their output schemas did not change (diff: `/5/description`
  changed; `/5/input_schema/properties/include_coverage` and
  `/5/output_schema/properties/pagination/anyOf/0/properties/coverage`
  added). Same in-process capture.

- Refreshed for EVID-1 (fusion identity): only the `search` description
  changed — the fusion sentence no longer says that a document surfacing in
  multiple sources ranks higher (rows of different tables sharing a URL stay
  separate rows). Every schema and annotation is unchanged (diff:
  `/5/description` only). Same in-process capture.

## Refreshing

Use the installed development virtual environment of the checkout being
captured. Choose a candidate path that does not already exist.

```sh
.venv/bin/python scripts/capture_legacy_tools.py /path/to/checkout /tmp/legacy-tools-candidate.json
diff -u tests/identity/fixtures/legacy-tools.json /tmp/legacy-tools-candidate.json
```

The capture binds an ephemeral loopback port, points the Datasette upstream at
loopback, disables the background warmer, and clears the upstream access token.
The only MCP requests are for initialization and tool definitions. Review any
diff before replacing the fixture; the boundary test pins whatever the server
actually serves, so an unexplained diff means the served contract changed.
