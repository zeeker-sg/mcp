# Rate Limits

Zeeker applies three rate-limit windows for the anonymous tier. All limits are per IP address
(identified by the first two octets — `ip_prefix` — not the full IP).

## Limit Windows

| Window | Limit | Source constant |
|--------|-------|----------------|
| Burst (token bucket capacity) | **20 requests** | `config.RATE_BURST = 20` |
| Sustained | **60 requests per minute** (1 token per second refill) | `config.RATE_SUSTAINED_PER_SECOND = 1.0` |
| Daily ceiling | **5,000 requests per IP per 24 hours** | `config.RATE_DAILY_LIMIT = 5_000` |

The daily window resets at **00:00 UTC** every day.

## How It Works

The rate limiter uses a token-bucket algorithm for burst and sustained limits:

- Each IP starts with a full bucket of 20 tokens.
- Each request consumes 1 token.
- Tokens refill at 1 per second (up to the burst cap of 20).
- Once the daily ceiling of 5,000 is reached, all further requests are rejected until UTC midnight.

## When Limits Are Exceeded

When any limit is exceeded, the server returns:

- **HTTP 429** (Too Many Requests)
- **`Retry-After` header** set to the number of seconds until the next token is available
- **Response body:**

```json
{
  "error": "rate_limited",
  "retry_after_seconds": 42
}
```

## Retry Semantics

Clients should:

1. Check for HTTP 429 before parsing the MCP response body.
2. Read the `Retry-After` header (or `retry_after_seconds` in the JSON body).
3. Wait at least that many seconds before retrying.
4. Do **not** retry immediately — the rate limiter will reject the request again.

## Capacity Summary

| Limit | Value |
|-------|-------|
| Maximum burst | 20 requests instantaneous |
| Sustained throughput | 60 requests/minute |
| Daily ceiling | 5,000 requests/day |
| Daily reset | 00:00 UTC |
| Retry signal | `Retry-After` header + `retry_after_seconds` JSON field |

## Notes

- The limits apply to every tool call and every request to the MCP endpoint.
- `/healthz` is not rate-limited for the platform's own loopback probe. A probe that
  reaches it through the reverse proxy is counted against the caller's IP bucket like any
  other request (it never calls upstream either way).
- The limiter keys on the client IP taken from `X-Forwarded-For` with
  `TRUSTED_PROXY_DEPTH = 1`. That is only safe because the reverse proxy **overwrites** the
  header with the peer address (`Caddyfile.prod`: `header_up X-Forwarded-For {remote_ip}`).
  A proxy that appends instead would let a client choose its own bucket by sending its own
  `X-Forwarded-For`.
- Rate limiting is applied before tool execution — a `rate_limited` response means no tool
  was called and no upstream data was fetched.
- The `rate_limited` error code appears in the [Error Catalog](errors.md) as an ASGI-layer
  response, not a ToolError.

## Capacity testing

The anonymous limits above (20 burst, 60/minute, 5,000/day per IP) are a client policy,
not a capacity limit: one runner at the PRD's 50 concurrent requests for 30 minutes needs
about 10,000 requests a minute and several hundred thousand in total, which is more than
100 times the daily allowance of one IP. Capacity is therefore measured **isolated from the
anonymous quotas**, and the quota policy itself is exercised separately. The PRD says to
use independent test identities or a private load harness, and that there is no
production bypass.

`scripts/perf/load_report.py --target-url https://<staging-host>` runs the capacity
workload over the real streamable-HTTP transport (`POST <host>/mcp/`, stateless
`tools/call`):

- **Staging only.** The host must be passed explicitly and must be loopback or carry a
  staging label (`staging`, `stage`, `stg`, `dev`, `test`, `qa`, `sandbox`, `preview`).
  `mcp.zeeker.sg`, `data.zeeker.sg` and every other host are refused. There is no flag to
  override this.
- **No evasion.** It sends no `X-Forwarded-For` and no `X-Soak-Bypass`, rotates no
  identity and never retries. The first HTTP 429 stops the run and marks it INVALID (it
  measured the limiter, not capacity).
- **Quota arithmetic first.** It prints planned requests against the limits declared with
  `--limit-burst/--limit-per-minute/--limit-per-day` (default: the anonymous limits) and
  refuses to start a plan they cannot carry. `--dry-run` stops there.
- **What to run:** declare the target's catalog size with `--catalog-size 1|10` (required
  for every run that sends requests: at `10` the over-cap all-databases search is the one
  refusal the harness accepts). After a restart, the cold start per class:

  ```
  uv run python scripts/perf/load_report.py --target-url https://<staging-host> \
      --catalog-size 1 --cold-only --fresh-server --json cold.json
  ```

  then the steady state and burst:

  ```
  uv run python scripts/perf/load_report.py --target-url https://<staging-host> \
      --catalog-size 1 --duration 1800 --concurrency 50 --burst 20 --fresh-server \
      --expected-latency-ms 10 \
      --limit-burst 200 --limit-per-minute 300000 --limit-per-day 10000000 \
      --server-log server.log --json run.json
  ```

  Repeat both with `--catalog-size 10` against the 10x catalog. Run them against a staging
  instance that gives the runner its own allowance, and declare that allowance with the
  `--limit-*` flags. The values above are an example sized for the gate: the run is unpaced, so
  it sends `workers x 60,000 / mean latency in ms` requests a minute (50 workers at 300 ms is
  10,000 a minute and 300,000 in all; at 20 ms it is 150,000 a minute and 4,500,000 in all).
  Planning for 10 ms means a healthy server cannot reach the declared daily allowance and end
  the run `INVALID`; that happens only below a 9 ms mean. The instance must really grant the
  runner at least that much, because one HTTP 429 also ends the run `INVALID`. An allowance
  sized for 300 ms (20,000 a minute, 1,000,000 a day) is reached by any server answering
  faster than about 90 ms on average. With the default anonymous limits the plan is refused. Add
  `--dry-run` first to see the quota arithmetic without sending anything. The steady-state
  phase is a weighted mix of every class, drawn from a seeded unbounded stream. It sends
  nothing after the `--duration` window. With `--rate-per-minute` it also sends at most the
  planned number of requests. Without it (the gate) the loop runs at the server's speed: the
  planned count, sized from `--expected-latency-ms` (default 300 ms), is only an estimate, and a
  faster server gets more requests, up to the declared `--limit-per-day` (reaching it stops the
  run, `INVALID`) — so plan with the fastest mean latency you expect, as the example does.
  The burst phase is search-heavy.
- **Only a complete gate run passes.** For a run, exit 0 is `PASS` only; `FAIL` 1, `INVALID`
  3 (stopped early, nothing sent, a phase or class missing), `DIAGNOSTIC` 4 (asked for less
  than the gate, e.g. `--cold-only`), `NOT_ESTABLISHED` 5 (a server-side figure is unknown).
  `--dry-run` sends nothing and prints no verdict (0 when the plan fits, 2 when refused).
- **Server-side figures are operator inputs.** The harness reads nothing but `tools/call`
  answers (it no longer polls `/admin/metrics`, which takes the soak bypass token).
  - *Pool timeouts:* pass the server's JSON log with `--server-log server.log`. The harness
    counts the `upstream_pool_timeout` events stamped inside the run's recorded window (a
    minute of slack each side); it saves that window in `run.json`, so
    `--from-run run.json --server-log server.log` counts the same way later. A log that
    does not cover the window (no server record within a minute of its start and of its end:
    an empty log, or one rotated or cut mid-run) gives an **unknown** count, not zero, and the
    verdict is `NOT_ESTABLISHED`. Counting by hand instead: count the events in the log cut to the run
    window, or read `pool_timeouts_total` from the last in-window event and subtract the
    counter reading taken **before** the run (the last such event before the window; `0` if
    the log since the process started has none). Do not subtract the
    first in-window event's value: that drops the first timeout. Give the count once,
    either through `--server-log` or as `pool_timeouts` in `--server-metrics`.
  - *Peak RSS:* sample it on the host and pass `--server-metrics server.json`
    (`{"peak_rss_mb": M}`, plus `"pool_timeouts": N` if counted by hand), or add it later
    with `--from-run run.json --server-metrics server.json`.

  See [the evidence note](../evidence/next/capacity-offline.md#operator-procedure-for-the-staging-run-what-is-still-open).
- The existing `.github/workflows/soak.yml` / `scripts/soak/` run is a different tool: a
  5.5-hour production run that uses a server-side rate-limit bypass token. It was not
  changed and the new tool does not use that mechanism; see the evidence note for why the
  two should be reconciled before the capacity gate is closed.
