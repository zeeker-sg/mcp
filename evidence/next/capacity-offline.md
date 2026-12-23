# Offline capacity evidence — PR 11 (PRD §6 Capacity gate, PERF-1)

**Offline mock numbers. Not production evidence, and not a pass of the Capacity gate.**
The upstream is an in-process `httpx.MockTransport` serving the captured fixtures with a fixed
sleep per request. The tools, caches, limiter, admission and deadline are the real ones; the
transport, the rate limiter, the reverse proxy, Datasette, the connection pool and the process
under test's own memory are not. Nothing here contacted `data.zeeker.sg` or `mcp.zeeker.sg`.

- Re-run after the review fixes (`rfix/E-11`, `3da1a4d`): the virtual-clock command below gives
  every cell of the virtual tables here unchanged, and the same FAIL verdict (exit 1). The
  real-time tables were not re-run (they depend on the machine).
- Re-run after the second review's fixes (one refusal rule for both runners, the
  search-contract duplicate rule, the bounded pacer): the virtual-clock command below gives the
  same report in every gate cell, with the same FAIL verdict and exit 1. The only line that
  differs between runs is the peak RSS of the test process (145 MB against 146 MB), which is a
  measurement, not a computed cell. Nothing in the virtual tables depended on the old rules; the
  standard query never produced an exempted refusal at 1×.
- Commit measured: `b25fa1c` on `feat/next-11-load-harness` (base `8d54099`); earlier baseline:
  [baseline-3171d2f.md](baseline-3171d2f.md).
- `SEARCH_RANKING=legacy` for the `@legacy` rows; `@ranked` rows run the BM25+RRF/passage path
  against the same mock (`bm25_rrf`). `FTS_WARMER_ENABLED=0`. Defaults for everything else
  (`UPSTREAM_MAX_CONCURRENCY=64`, direct reserve 16, search share 47, plan cap 32,
  dispatch budget 3.0 s, tool deadline 12 s).
- Tool: `scripts/perf/load_report.py` (see README). Concurrency 50 in one event loop, one burst of
  50 calls per class per phase (warm: 2 bursts of 50 for the virtual run, 1 for the real-time
  run, after a zero-latency warm-up), plus a mixed workload and a cancellation probe.

## Commands

```
export UV_CACHE_DIR="$TMPDIR/uv-cache"
# deterministic queueing model (virtual clock: CPU time is not counted)
uv run python scripts/perf/load_report.py --virtual --quiet --latencies-ms 20,50,100,150,200,300 \
    --catalog-sizes 1,10 --rankings legacy,bm25_rrf --json virtual.json > virtual.md
# real time (includes this laptop's CPU for 50 in-process concurrent calls, sandboxed)
uv run python scripts/perf/load_report.py --quiet --latencies-ms 20,100,200 --catalog-sizes 1,10 \
    --rankings legacy,bm25_rrf --cold-rounds 1 --warm-rounds 1 --mixed-calls 100 --json real.json > real.md
```

Both exit 1 (the grid deliberately includes latencies where the gate fails). The CI test is
`tests/test_load_report.py` (virtual clock, < 10 s).

How to read a cell: `PASS 100/200` is p50/p95 in ms for that class and latency, over 100 calls,
with ≥ 99.5% of calls **complete and correct** (rows and count equal to the reference answer,
a citation on every row, no coverage gap). `FAIL` names any of: p50 ≥ 300, p95 ≥ 1500,
complete-correct rate < 99.5%, a pool timeout, or an undrained limiter. Cold = fresh caches,
a burst of 50; warm = caches populated. `refused by design` = the 10× catalog makes the
all-databases scope exceed the 32-target plan cap, which the server refuses on purpose with
its fixed over-cap literal (`invalid_query: search scope too broad; …`, SRCH-1); it is not a
failure and not counted. That is the **only** exempt refusal, and both runners apply the same
rule (`tests/perf/capacity.py` `is_refused_by_design`): only that class, only at a catalog
size where the server's own planner exceeds the cap, only with that literal. Any other
refusal — a blank query's `invalid_query`, any error at 1×, the over-cap literal on another
scope — fails its class. The `--target-url` runner applies it to the catalog size the
operator declares with `--catalog-size` (required for a run; an undeclared size exempts
nothing and cannot pass).

## What changed in the upstream request counts (Part A)

Measured with the contract harness (`legacy_env`, same scenarios as the baseline); payloads are
byte-identical to the frozen goldens. Corrections are recorded in
`tests/fixtures/contract/expected_corrections.json` (14 entries).

| scenario | before cold → warm (baseline-3171d2f) | after cold → warm | what went |
|---|---|---|---|
| describe_table | 4 → 2 | **3 → 0** | `/{db}.json` fetched twice cold; schema document re-read every warm call |
| query_table (light / columns / filter) | 3 → 2 | 3 → **1** | schema document re-read every call |
| query_table cursor round trip (pdpc) | 5 → 4 | **4 → 2** | same |
| list_databases | 6 → 6 | 6 → 6 | live view, by design (no cache) |
| list_tables | 2 → 1 | 2 → 1 | not changed here (still one summary read per call) |
| fetch | 2 → 1 | 2 → 1 | |
| every search scenario | unchanged | unchanged | |

A warm `describe_table` now makes **no** upstream request; its latency is the in-process cost only.
The browse path (`list_databases` + `list_tables` of every database) is 13 requests
(`summary: 12, metadata: 1`) at both 1× and 10× with **0 per-table schema requests**.

Hard rules, each with a test in `tests/test_upstream_work_reduction.py`: an expired summary is never
served (warm → expire → upstream 500 → the call errors, nothing stale); a summary that stops
listing a table closes access after expiry; a failed or malformed read is not cached; a hidden
table or column and a nonexistent one cause the identical set of upstream requests and neither
reads the schema document.

## Results, virtual clock (queueing model)

Catalog ×1 = 9 collections / 23 tables; ×10 = 90 / 266 (unrelated synthetic entries, ≥ 10× of both).

#### Gate, warm, catalog x1 (cell: verdict p50/p95 ms)

| class | 20 ms | 50 ms | 100 ms | 150 ms | 200 ms | 300 ms | first fails at |
|---|---|---|---|---|---|---|---|
| list_databases | PASS 80/140 | PASS 200/350 | FAIL 400/700 | FAIL 600/1050 | FAIL 800/1400 | FAIL 1200/2100 | 100 ms |
| list_tables | PASS 20/20 | PASS 50/50 | PASS 100/100 | PASS 150/150 | PASS 200/200 | FAIL 300/300 | 300 ms |
| describe_table | PASS 0/0 | PASS 0/0 | PASS 0/0 | PASS 0/0 | PASS 0/0 | PASS 0/0 | - |
| query_table | PASS 20/20 | PASS 50/50 | PASS 100/100 | PASS 150/150 | PASS 200/200 | FAIL 300/300 | 300 ms |
| fetch | PASS 20/20 | PASS 50/50 | PASS 100/100 | PASS 150/150 | PASS 200/200 | FAIL 300/300 | 300 ms |
| search_default@legacy | PASS 100/160 | PASS 250/400 | FAIL 500/800 | FAIL 750/1200 | FAIL 1000/1600 | FAIL 1500/2400 | 100 ms |
| search_collection@legacy | PASS 20/40 | PASS 50/100 | PASS 100/200 | PASS 150/300 | PASS 200/400 | FAIL 300/600 | 300 ms |
| search_widest@legacy | PASS 260/480 | FAIL 650/1200 | FAIL 1300/2400 | FAIL 1050/2700 | FAIL 400/2600 | FAIL 300/2400 | 50 ms |
| search_all_databases@legacy | PASS 260/480 | FAIL 650/1200 | FAIL 1300/2400 | FAIL 1050/2700 | FAIL 400/2600 | FAIL 300/2400 | 50 ms |
| search_default@ranked | PASS 100/200 | PASS 250/500 | FAIL 500/1000 | FAIL 750/1500 | FAIL 1000/2000 | FAIL 1200/2700 | 100 ms |
| search_collection@ranked | PASS 40/60 | PASS 100/150 | PASS 200/300 | FAIL 300/450 | FAIL 400/600 | FAIL 600/900 | 150 ms |
| search_widest@ranked | PASS 260/480 | FAIL 650/1200 | FAIL 1300/2400 | FAIL 1050/2700 | FAIL 400/2600 | FAIL 300/2400 | 50 ms |
| search_all_databases@ranked | PASS 260/480 | FAIL 650/1200 | FAIL 1300/2400 | FAIL 1050/2700 | FAIL 400/2600 | FAIL 300/2400 | 50 ms |

#### Gate, cold, catalog x1 (cell: verdict p50/p95 ms)

| class | 20 ms | 50 ms | 100 ms | 150 ms | 200 ms | 300 ms | first fails at |
|---|---|---|---|---|---|---|---|
| list_databases | PASS 80/140 | PASS 200/350 | FAIL 400/700 | FAIL 600/1050 | FAIL 800/1400 | FAIL 1200/2100 | 100 ms |
| list_tables | PASS 40/40 | PASS 100/100 | PASS 200/200 | FAIL 300/300 | FAIL 400/400 | FAIL 600/600 | 150 ms |
| describe_table | PASS 60/60 | PASS 150/150 | FAIL 300/300 | FAIL 450/450 | FAIL 600/600 | FAIL 900/900 | 100 ms |
| query_table | PASS 60/60 | PASS 150/150 | FAIL 300/300 | FAIL 450/450 | FAIL 600/600 | FAIL 900/900 | 100 ms |
| fetch | PASS 40/40 | PASS 100/100 | PASS 200/200 | FAIL 300/300 | FAIL 400/400 | FAIL 600/600 | 150 ms |
| search_default@legacy | PASS 120/180 | FAIL 300/450 | FAIL 600/900 | FAIL 900/1350 | FAIL 1200/1800 | FAIL 1800/2700 | 50 ms |
| search_collection@legacy | PASS 40/60 | PASS 100/150 | PASS 200/300 | FAIL 300/450 | FAIL 400/600 | FAIL 600/900 | 150 ms |
| search_widest@legacy | PASS 280/500 | FAIL 700/1250 | FAIL 1400/2500 | FAIL 1200/2850 | FAIL 600/2800 | FAIL 600/2700 | 50 ms |
| search_all_databases@legacy | PASS 280/500 | FAIL 700/1250 | FAIL 1400/2500 | FAIL 1200/2850 | FAIL 600/2800 | FAIL 600/2700 | 50 ms |
| search_default@ranked | PASS 120/220 | FAIL 300/550 | FAIL 600/1100 | FAIL 900/1650 | FAIL 1200/2200 | FAIL 1500/3000 | 50 ms |
| search_collection@ranked | PASS 60/80 | PASS 150/200 | PASS 300/400 | FAIL 450/600 | FAIL 600/800 | FAIL 900/1200 | 150 ms |
| search_widest@ranked | PASS 280/500 | FAIL 700/1250 | FAIL 1400/2500 | FAIL 1200/2850 | FAIL 600/2800 | FAIL 600/2700 | 50 ms |
| search_all_databases@ranked | PASS 280/500 | FAIL 700/1250 | FAIL 1400/2500 | FAIL 1200/2850 | FAIL 600/2800 | FAIL 600/2700 | 50 ms |

#### Gate, warm, catalog x10 (cell: verdict p50/p95 ms)

| class | 20 ms | 50 ms | 100 ms | 150 ms | 200 ms | 300 ms | first fails at |
|---|---|---|---|---|---|---|---|
| list_databases | PASS 80/140 | PASS 200/350 | FAIL 400/700 | FAIL 600/1050 | FAIL 800/1400 | FAIL 1200/2100 | 100 ms |
| list_tables | PASS 20/20 | PASS 50/50 | PASS 100/100 | PASS 150/150 | PASS 200/200 | PASS 300/300 | - |
| describe_table | PASS 0/0 | PASS 0/0 | PASS 0/0 | PASS 0/0 | PASS 0/0 | PASS 0/0 | - |
| query_table | PASS 20/20 | PASS 50/50 | PASS 100/100 | PASS 150/150 | PASS 200/200 | PASS 300/300 | - |
| fetch | PASS 20/20 | PASS 50/50 | PASS 100/100 | PASS 150/150 | PASS 200/200 | PASS 300/300 | - |
| search_default@legacy | PASS 100/160 | PASS 250/400 | FAIL 500/800 | FAIL 750/1200 | FAIL 1000/1600 | FAIL 1500/2400 | 100 ms |
| search_collection@legacy | PASS 20/40 | PASS 50/100 | PASS 100/200 | PASS 150/300 | PASS 200/400 | PASS 300/600 | - |
| search_widest@legacy | PASS 260/480 | FAIL 650/1200 | FAIL 1300/2400 | FAIL 1050/2700 | FAIL 400/2600 | FAIL 300/2700 | 50 ms |
| search_all_databases@legacy | refused by design | refused by design | refused by design | refused by design | refused by design | refused by design | n/a |
| search_default@ranked | PASS 100/200 | PASS 250/500 | FAIL 500/1000 | FAIL 750/1500 | FAIL 1000/2000 | FAIL 1500/3000 | 100 ms |
| search_collection@ranked | PASS 40/60 | PASS 100/150 | PASS 200/300 | PASS 300/450 | FAIL 400/600 | FAIL 600/900 | 200 ms |
| search_widest@ranked | PASS 260/480 | FAIL 650/1200 | FAIL 1300/2400 | FAIL 1050/2700 | FAIL 400/2600 | FAIL 300/2700 | 50 ms |
| search_all_databases@ranked | refused by design | refused by design | refused by design | refused by design | refused by design | refused by design | n/a |

#### Gate, cold, catalog x10 (cell: verdict p50/p95 ms)

| class | 20 ms | 50 ms | 100 ms | 150 ms | 200 ms | 300 ms | first fails at |
|---|---|---|---|---|---|---|---|
| list_databases | PASS 80/140 | PASS 200/350 | FAIL 400/700 | FAIL 600/1050 | FAIL 800/1400 | FAIL 1200/2100 | 100 ms |
| list_tables | PASS 40/40 | PASS 100/100 | PASS 200/200 | PASS 300/300 | FAIL 400/400 | FAIL 600/600 | 200 ms |
| describe_table | PASS 60/60 | PASS 150/150 | FAIL 300/300 | FAIL 450/450 | FAIL 600/600 | FAIL 900/900 | 100 ms |
| query_table | PASS 60/60 | PASS 150/150 | FAIL 300/300 | FAIL 450/450 | FAIL 600/600 | FAIL 900/900 | 100 ms |
| fetch | PASS 40/40 | PASS 100/100 | PASS 200/200 | PASS 300/300 | FAIL 400/400 | FAIL 600/600 | 200 ms |
| search_default@legacy | PASS 120/180 | FAIL 300/450 | FAIL 600/900 | FAIL 900/1350 | FAIL 1200/1800 | FAIL 1800/2700 | 50 ms |
| search_collection@legacy | PASS 40/60 | PASS 100/150 | PASS 200/300 | PASS 300/450 | FAIL 400/600 | FAIL 600/900 | 200 ms |
| search_widest@legacy | PASS 280/500 | FAIL 700/1250 | FAIL 1400/2500 | FAIL 1200/2850 | FAIL 600/2800 | FAIL 600/3000 | 50 ms |
| search_all_databases@legacy | refused by design | refused by design | refused by design | refused by design | refused by design | refused by design | n/a |
| search_default@ranked | PASS 120/220 | FAIL 300/550 | FAIL 600/1100 | FAIL 900/1650 | FAIL 1200/2200 | FAIL 1800/3300 | 50 ms |
| search_collection@ranked | PASS 60/80 | PASS 150/200 | FAIL 300/400 | FAIL 450/600 | FAIL 600/800 | FAIL 900/1200 | 100 ms |
| search_widest@ranked | PASS 280/500 | FAIL 700/1250 | FAIL 1400/2500 | FAIL 1200/2850 | FAIL 600/2800 | FAIL 600/3000 | 50 ms |
| search_all_databases@ranked | refused by design | refused by design | refused by design | refused by design | refused by design | refused by design | n/a |

#### Gate, mixed workload (warm), catalog x1

| class | 20 ms | 50 ms | 100 ms | 150 ms | 200 ms | 300 ms | first fails at |
|---|---|---|---|---|---|---|---|
| search_default@legacy (mixed) | PASS 80/140 | PASS 200/350 | FAIL 400/700 | FAIL 600/1050 | FAIL 800/1400 | FAIL 900/1500 | 100 ms |
| query_table (mixed) | PASS 20/20 | PASS 50/50 | PASS 100/100 | PASS 150/150 | PASS 200/200 | FAIL 300/300 | 300 ms |
| list_databases (mixed) | PASS 40/40 | PASS 100/100 | PASS 200/200 | FAIL 300/300 | FAIL 400/400 | FAIL 600/600 | 150 ms |
| list_tables (mixed) | PASS 20/20 | PASS 50/50 | PASS 100/100 | PASS 150/150 | PASS 200/200 | FAIL 300/300 | 300 ms |
| search_collection@legacy (mixed) | PASS 100/140 | PASS 250/350 | FAIL 500/700 | FAIL 750/1050 | FAIL 1000/1400 | FAIL 1500/1500 | 100 ms |
| search_widest@legacy (mixed) | PASS 100/120 | PASS 250/300 | FAIL 500/600 | FAIL 750/900 | FAIL 1000/1200 | FAIL 1200/1500 | 100 ms |
| fetch (mixed) | PASS 20/40 | PASS 50/100 | PASS 100/200 | PASS 150/300 | PASS 200/400 | FAIL 300/600 | 300 ms |
| describe_table (mixed) | PASS 0/0 | PASS 0/0 | PASS 0/0 | PASS 0/0 | PASS 0/0 | PASS 0/0 | - |
| search_default@ranked (mixed) | PASS 100/160 | PASS 250/400 | FAIL 500/800 | FAIL 750/1200 | FAIL 1000/1600 | FAIL 1500/2400 | 100 ms |
| search_collection@ranked (mixed) | PASS 120/160 | PASS 300/400 | FAIL 600/800 | FAIL 900/1200 | FAIL 1200/1600 | FAIL 1800/2400 | 100 ms |
| search_widest@ranked (mixed) | PASS 120/160 | PASS 300/400 | FAIL 600/800 | FAIL 900/1200 | FAIL 1200/1600 | FAIL 1800/2400 | 100 ms |

(The ×10 mixed table is in `virtual.json`/`real.json`; it differs from ×1 only where noted below.)

## Results, real time (this laptop, sandboxed)

#### Gate, warm, catalog x1 (cell: verdict p50/p95 ms)

| class | 20 ms | 100 ms | 200 ms | first fails at |
|---|---|---|---|---|
| list_databases | PASS 108/170 | FAIL 426/725 | FAIL 818/1419 | 100 ms |
| list_tables | PASS 46/52 | PASS 120/126 | PASS 223/227 | - |
| describe_table | PASS 26/44 | PASS 18/30 | PASS 20/32 | - |
| query_table | PASS 75/92 | PASS 118/126 | PASS 218/228 | - |
| fetch | PASS 52/69 | PASS 118/125 | PASS 218/228 | - |
| search_default@legacy | PASS 124/205 | FAIL 520/836 | FAIL 1027/1640 | 100 ms |
| search_collection@legacy | PASS 60/76 | PASS 133/210 | PASS 226/409 | - |
| search_widest@legacy | FAIL 347/612 | FAIL 1357/2519 | FAIL 423/2667 | 20 ms |
| search_all_databases@legacy | FAIL 316/579 | FAIL 1386/2506 | FAIL 423/2685 | 20 ms |
| search_default@ranked | PASS 152/250 | FAIL 538/1042 | FAIL 1037/2038 | 100 ms |
| search_collection@ranked | PASS 73/109 | PASS 233/332 | FAIL 416/615 | 200 ms |
| search_widest@ranked | FAIL 383/659 | FAIL 1372/2531 | FAIL 426/2681 | 20 ms |
| search_all_databases@ranked | FAIL 375/663 | FAIL 1378/2524 | FAIL 425/2684 | 20 ms |

#### Gate, cold, catalog x1 (cell: verdict p50/p95 ms)

| class | 20 ms | 100 ms | 200 ms | first fails at |
|---|---|---|---|---|
| list_databases | PASS 107/173 | FAIL 418/723 | FAIL 815/1419 | 100 ms |
| list_tables | PASS 164/174 | PASS 300/305 | FAIL 482/488 | 200 ms |
| describe_table | PASS 138/145 | FAIL 362/366 | FAIL 664/668 | 100 ms |
| query_table | PASS 245/296 | FAIL 450/490 | FAIL 766/815 | 100 ms |
| fetch | PASS 232/287 | FAIL 344/388 | FAIL 566/612 | 100 ms |
| search_default@legacy | PASS 180/264 | FAIL 633/946 | FAIL 1246/1858 | 100 ms |
| search_collection@legacy | PASS 240/292 | FAIL 381/427 | FAIL 566/618 | 100 ms |
| search_widest@legacy | FAIL 362/625 | FAIL 1377/2543 | FAIL 453/2682 | 20 ms |
| search_all_databases@legacy | FAIL 361/628 | FAIL 1377/2511 | FAIL 451/2680 | 20 ms |
| search_default@ranked | PASS 200/296 | FAIL 649/1153 | FAIL 1248/2254 | 100 ms |
| search_collection@ranked | PASS 200/214 | FAIL 331/428 | FAIL 628/826 | 100 ms |
| search_widest@ranked | FAIL 398/674 | FAIL 1283/2442 | FAIL 477/2720 | 20 ms |
| search_all_databases@ranked | FAIL 386/692 | FAIL 1384/2564 | FAIL 454/2683 | 20 ms |

#### Gate, warm, catalog x10 (cell: verdict p50/p95 ms)

| class | 20 ms | 100 ms | 200 ms | first fails at |
|---|---|---|---|---|
| list_databases | PASS 270/314 | FAIL 462/723 | FAIL 891/1492 | 100 ms |
| list_tables | PASS 182/194 | PASS 246/255 | FAIL 360/371 | 200 ms |
| describe_table | PASS 102/174 | PASS 98/176 | PASS 95/169 | - |
| query_table | PASS 197/286 | PASS 240/330 | FAIL 313/418 | 200 ms |
| fetch | PASS 210/310 | PASS 216/303 | PASS 287/380 | - |
| search_default@legacy | PASS 120/195 | FAIL 516/831 | FAIL 1031/1640 | 100 ms |
| search_collection@legacy | PASS 49/57 | PASS 126/208 | PASS 225/408 | - |
| search_widest@legacy | FAIL 581/854 | FAIL 1449/2625 | FAIL 445/2713 | 20 ms |
| search_all_databases@legacy | refused by design | refused by design | refused by design | n/a |
| search_default@ranked | PASS 136/234 | FAIL 540/1049 | FAIL 1034/2039 | 100 ms |
| search_collection@ranked | PASS 70/91 | PASS 214/312 | FAIL 412/611 | 200 ms |
| search_widest@ranked | FAIL 689/959 | FAIL 1477/2655 | FAIL 452/2726 | 20 ms |
| search_all_databases@ranked | refused by design | refused by design | refused by design | n/a |

#### Gate, cold, catalog x10 (cell: verdict p50/p95 ms)

| class | 20 ms | 100 ms | 200 ms | first fails at |
|---|---|---|---|---|
| list_databases | FAIL 379/391 | FAIL 423/733 | FAIL 836/1457 | 20 ms |
| list_tables | PASS 221/235 | FAIL 308/322 | FAIL 481/496 | 100 ms |
| describe_table | PASS 281/286 | FAIL 524/529 | FAIL 818/822 | 100 ms |
| query_table | FAIL 346/408 | FAIL 638/699 | FAIL 945/986 | 20 ms |
| fetch | FAIL 392/434 | FAIL 415/451 | FAIL 481/547 | 20 ms |
| search_default@legacy | PASS 190/262 | FAIL 638/951 | FAIL 1246/1856 | 100 ms |
| search_collection@legacy | PASS 200/257 | FAIL 364/406 | FAIL 540/624 | 100 ms |
| search_widest@legacy | FAIL 680/966 | FAIL 560/1092 | FAIL 776/1595 | 20 ms |
| search_all_databases@legacy | refused by design | refused by design | refused by design | n/a |
| search_default@ranked | PASS 184/282 | FAIL 651/1156 | FAIL 1268/2273 | 100 ms |
| search_collection@ranked | PASS 162/173 | FAIL 323/420 | FAIL 624/824 | 100 ms |
| search_widest@ranked | FAIL 424/613 | FAIL 526/1159 | FAIL 781/1594 | 20 ms |
| search_all_databases@ranked | refused by design | refused by design | refused by design | n/a |

## Per-class detail at 100 ms upstream latency, ×1, real time

| class | phase | calls | complete | refused | p50 / p95 / max ms | upstream req/call (cold, warm) | peak in-flight upstream | queue peak* | admission waiting peak |
|---|---|---:|---:|---:|---|---|---:|---:|---:|
| list_databases | cold | 50 | 50 | 0 | 418 / 723 / 723 | 6, 6 | 47 | 253 | 0 |
| list_databases | warm | 50 | 50 | 0 | 426 / 725 / 725 | 6, 6 | 47 | 253 | 0 |
| list_tables | cold | 50 | 50 | 0 | 300 / 305 / 305 | 2, 1 | 50 | 0 | 0 |
| list_tables | warm | 50 | 50 | 0 | 120 / 126 / 126 | 2, 1 | 50 | 0 | 0 |
| describe_table | cold | 50 | 50 | 0 | 362 / 366 / 366 | 3, 0 | 1 | 0 | 0 |
| describe_table | warm | 50 | 50 | 0 | 18 / 30 / 31 | 3, 0 | 0 | 0 | 0 |
| query_table | cold | 50 | 50 | 0 | 450 / 490 / 491 | 3, 1 | 50 | 0 | 0 |
| query_table | warm | 50 | 50 | 0 | 118 / 126 / 126 | 3, 1 | 50 | 0 | 0 |
| fetch | cold | 50 | 50 | 0 | 344 / 388 / 388 | 2, 1 | 50 | 0 | 0 |
| fetch | warm | 50 | 50 | 0 | 118 / 125 / 125 | 2, 1 | 50 | 0 | 0 |
| search_default@legacy | cold | 50 | 50 | 0 | 633 / 946 / 1038 | 10, 7 | 44 | 0 | 44 |
| search_default@legacy | warm | 50 | 50 | 0 | 520 / 836 / 930 | 10, 7 | 44 | 0 | 44 |
| search_collection@legacy | cold | 50 | 50 | 0 | 381 / 427 / 427 | 2, 1 | 47 | 0 | 3 |
| search_collection@legacy | warm | 50 | 50 | 0 | 133 / 210 / 210 | 2, 1 | 47 | 0 | 3 |
| search_widest@legacy | cold | 50 | 48 | 2 | 1377 / 2543 / 2643 | 25, 19 | 43 | 0 | 48 |
| search_widest@legacy | warm | 50 | 50 | 0 | 1357 / 2519 / 2620 | 25, 19 | 45 | 0 | 48 |
| search_all_databases@legacy | cold | 50 | 48 | 2 | 1377 / 2511 / 2612 | 25, 19 | 43 | 0 | 48 |
| search_all_databases@legacy | warm | 50 | 50 | 0 | 1386 / 2506 / 2606 | 25, 19 | 41 | 0 | 48 |
| search_default@ranked | cold | 50 | 50 | 0 | 649 / 1153 / 1160 | 12, 9 | 46 | 0 | 45 |
| search_default@ranked | warm | 50 | 50 | 0 | 538 / 1042 / 1049 | 12, 9 | 46 | 0 | 45 |
| search_collection@ranked | cold | 50 | 50 | 0 | 331 / 428 / 428 | 3, 2 | 46 | 0 | 27 |
| search_collection@ranked | warm | 50 | 50 | 0 | 233 / 332 / 334 | 3, 2 | 46 | 0 | 27 |
| search_widest@ranked | cold | 50 | 46 | 4 | 1283 / 2442 / 2543 | 28, 22 | 47 | 0 | 48 |
| search_widest@ranked | warm | 50 | 50 | 0 | 1372 / 2531 / 2631 | 28, 22 | 47 | 0 | 48 |
| search_all_databases@ranked | cold | 50 | 48 | 2 | 1384 / 2564 / 2664 | 28, 22 | 47 | 0 | 48 |
| search_all_databases@ranked | warm | 50 | 50 | 0 | 1378 / 2524 / 2624 | 28, 22 | 47 | 0 | 48 |

\* queue peak is sampled when an upstream request starts or ends, so it is a lower bound.
Incorrect, partial and errored answers were **0** in every phase of both runs; refusals
(`upstream_unavailable: search capacity is busy; retry later` or the dispatch deadline) are
counted separately and only occur in the `search_widest` / `search_all_databases` classes at
high latency and in `search_default@ranked` at 300 ms. Cancellation probe (cancel half of 50
in-flight calls): every survivor complete and correct, the limiter, admission and in-flight
counters back to zero, the upstream saw the cancellations. Pool timeouts: 0, read from the
server's own upstream client (but see below: a `MockTransport` has no pool, so 0 is expected). 10× catalog stability (dispatch count, plan size, rows,
cold and warm requests per call for one approved collection): identical for every class in
the report ("Catalog growth" table in the generated markdown).

## Verdict per class

The offline gate evaluated per class and latency (the cell tables above are the full record).
"Stops meeting the gate at" is the lowest mock latency in the grid at which the class fails
(warm, ×1, virtual / real). A class whose **one** upstream round trip alone is ≥ 300 ms
cannot meet p50 < 300 ms whatever the server does; that row says nothing about the server.

| class | meets the gate up to (virtual, warm, ×1) | first failure and why |
|---|---|---|
| describe_table | every latency (0 upstream requests warm) | cold: 100 ms (3 round trips × 100 ms at p50 = 300) |
| list_tables | 200 ms | 300 ms: p50 = one round trip = 300 ms (not < 300) |
| query_table | 200 ms | 300 ms: same; cold 100 ms (3 serial requests) |
| fetch | 200 ms | 300 ms: same; cold 150 ms |
| list_databases | 50 ms | 100 ms: 6 requests per call × 50 calls through the limiter = 300 requests, p50 400 ms |
| search_default (7 targets) | 50 ms | 100 ms: p50 500 ms. Throughput bound: 47 search slots / 7 targets = 6 searches at a time, 50 searches in a burst = 9 waves of one round trip |
| search_collection (1 target) | legacy 200 ms; ranked 100 ms | legacy 300 ms (one round trip = 300); ranked 150 ms (2 targets per call, so about 23 searches share the 47 slots and a burst of 50 takes 3 waves). Cold ranked ×10: 100 ms |
| search_widest (19 targets) / all_databases | 20 ms | 50 ms: p50 650, p95 1200 (19 targets, 2 searches at a time = 25 waves); ≥ 150 ms: 24–64% of calls are refused as "capacity is busy" |

So: **every direct tool meets p50 < 300 ms and p95 < 1.5 s at 50 concurrent calls while one
upstream round trip is below ~150–200 ms, and search does not.** Default search fails p50 once
upstream is ≥ 100 ms per request (p95 1.5 s is crossed at 150–200 ms); the widest scopes fail
already at 50 ms, and above ~150 ms they also fail the 99.5% complete-correct rule because the
admission queue refuses calls it cannot serve inside the 3.0 s dispatch budget. That refusal is
the designed behaviour (fast, honest `upstream_unavailable`, nothing partial or wrong) — it is
the reason latency alone cannot be the gate — but it is a capacity finding: at 50 simultaneous
searches against a 100+ ms upstream the connector as sized does not meet the gate for search.

### The deadline change and the search tail

- The worst warm call in the grid is **2.85–3.0 s** (virtual 150 ms and 300 ms, `search_widest`,
  and the 2.6–2.9 s real-time maxima at 100–200 ms): a search that waited in admission and ran
  within its 3.0 s dispatch budget. This is the "about 3.1 s" bound of `SEARCH_DEADLINE_S`
  (3.0 s dispatch + 0.1 s merge) showing up in the data. Before the deadline change there was no
  such bound; the cost of the bound is that the tail now sits near it for the broad classes.
- I could **not** reproduce a p50 regression against the pre-deadline code offline: no
  pre-deadline measurement exists in this tree, I did not check out other commits or branches,
  and the baseline in `baseline-3171d2f.md` used a different method (100 calls, background CPU
  from the single-loop mock) so its numbers (`search_defaults` c50 p50 1230 ms, p95 1375 ms at
  20 ms) are not comparable with the 50-call bursts here (124 ms / 205 ms real time warm at
  20 ms). What the model shows is a throughput bound that is independent of the deadline
  work: 47 slots, 7 targets per default search. Admission is FIFO, so the median completes in
  about half the time of the burst's last call; under whole-search admission the *last* calls
  wait longest and the refusals happen at the tail. Whether the median got worse in production
  versus the pre-deadline fan-out needs the staging soak, not this tool.

## Cost that grows with the catalog (not dispatch counts)

Dispatch counts, plan size and rows are identical at 1× and 10× for every class (the stability
checks fail the verdict if not). **CPU does grow**, visible only in the real-time run:
warm `list_tables` p50 at 20 ms upstream was 46 ms at 1× and 182 ms at 10×; warm
`describe_table` (0 upstream requests) 26 → 102 ms; `query_table` 75 → 197 ms; `search_widest`
347 → 581 ms. The virtual clock shows no difference. I did not profile it; plausible sources are
parsing and walking the larger summary documents and the larger mock responses (that cost is
also in the mock, not only in the server). Treat as a lead for production profiling, not a finding about the server.

## What this does not show

- **Production percentiles.** A fixed-sleep mock has no variance, no slow tail, no Datasette
  contention. Latency here is queueing arithmetic plus this laptop's CPU.
- **Real RSS.** The "RSS" the tool reports is the peak of the whole test process
  (≈124–147 MB), which includes the interpreter, FastMCP, the mock upstream, the load generator
  and, in CI, pytest. Per-phase before/after values are not available in this sandbox (`ps` is
  blocked; `/proc` does not exist on macOS), so only the peak (`ru_maxrss`) is reported. It
  proves nothing about the 256 MB steady-state gate.
- **Real connection-pool behaviour.** `MockTransport` has no pool, so offline the server's
  pool-timeout count is 0 by construction. The count itself is real: the upstream client
  (`core/http_client.py`) counts every `httpx.PoolTimeout` before it is translated into the
  caller's error (`query_timeout` from `DatasetteClient`, `upstream_unavailable` from
  `query_table`), the in-process harness reads that counter around every burst, and
  `tests/test_capacity_gate.py` injects one upstream pool timeout into 1,000 warm
  `query_table` calls: 99.9% complete-correct, above the 99.5% threshold, and the row still
  FAILS on "1 upstream pool timeouts (server side)". Before this, that run passed and
  reported zero pool timeouts. On staging the harness cannot see the server's pool; the
  operator supplies the count (below), and without it the verdict is `NOT_ESTABLISHED`.
- **The 30-minute staging soak, the burst against the real rate limiter, cold start of a
  real process, and any run through the production reverse proxy.**
- **Proxy disconnect propagation.** Cancellation is tested in-process; whether the proxy turns
  a client disconnect into an ASGI disconnect is unproven.
- **Limiter sizing.** `UPSTREAM_MAX_CONCURRENCY` defaults to 64 while a single Datasette process
  has `num_sql_threads` = 3 (default). The upstream, not this limiter, is then the real
  bottleneck and a mock that answers 64 requests at once hides it. **I did not retune anything.**
  The sizing procedure below is how to size it from measurements.
- **A pass.** This run proves the tool, the stability properties and the request-count
  reductions. The gate verdict above is FAIL for the broad search classes under a ≥ 50–100 ms
  upstream and is unknown for production.

## Operator sizing procedure (UPSTREAM_MAX_CONCURRENCY, direct reserve, admission width)

1. **Measure the upstream, not the connector.** On the staging Datasette, with the connector
   idle, run `scripts/perf/load_report.py --target-url https://<staging> --cold-only --catalog-size 1 --fresh-server`
   (a diagnostic run: it exits 4, `DIAGNOSTIC`, never as a gate verdict)
   and note `describe_table`/`query_table` single-call latency `L` (one upstream round trip ≈ L)
   and Datasette's `num_sql_threads` `T`. Datasette answers about `T / L` requests per second
   (e.g. T = 3, L = 100 ms → 30 req/s); more concurrent requests only queue there.
2. **`UPSTREAM_MAX_CONCURRENCY`** ≈ `T` plus a small multiple for network overlap (start at
   `2T`–`4T`, i.e. 6–12 for T = 3), never above what the upstream proves it sustains. Re-run the
   steady state; raise it only while p95 of the direct tools falls and Datasette's own p95 stays flat.
3. **Direct reserve (`UPSTREAM_DIRECT_RESERVED`)** ≥ the number of direct requests in flight at the
   expected peak of simultaneous direct calls × requests per call (cold `query_table` = 3, warm = 1;
   cold `describe_table` = 3, warm = 0). A quarter of the total is the default; keep it ≥ 2–3 ×
   the peak concurrent direct callers you expect, and below the total minus the background slot.
4. **Search admission width** = total − direct reserve − background (the search share). One search
   holds one permit per target (default scope 7, one collection 1–2, widest 19). The sustainable
   search rate is `⌊share ÷ targets⌋ ÷ L` searches/s; compare it with the expected arrival rate. If it
   is lower, searches queue and are refused after the 3.0 s dispatch budget: scope the default
   search down or raise capacity at the upstream, do not raise the deadline.
5. **Re-run** steady state at 50 concurrent for 30 min against staging with an isolated runner
   allowance (`docs/rate-limits.md#capacity-testing`) and read `list_databases`, one search per
   scope and the mixed workload per class; the gate needs ≥ 99.5% complete-correct, so a refused
   search counts against it.
6. Record `L`, `T`, the three settings and the verdict next to the run's JSON.

## Operator procedure for the staging run (what is still open)

The `--target-url` verdict is one of five. Only `PASS` exits 0, and only a run that asked for
the whole gate, ran all of it, and has every criterion known and passing gets it:

| verdict | exit | when |
|---|---:|---|
| `PASS` | 0 | cold samples of every class, 50 workers for 1800 s, a burst; nothing stopped it; every row passes; `--fresh-server`; the server figures are supplied and pass |
| `FAIL` | 1 | a measured criterion fails (latency, complete-correct, client or server pool timeouts, server RSS) |
| — | 2 | refused target, plan or input; bad usage |
| `INVALID` | 3 | not a measurement: stopped by the request budget, an HTTP 429 or a harness error; nothing sent; a requested class with no cold sample; the steady state shorter than asked or a mix class with no sample; burst requests not all sent; nothing produced a valid reference |
| `DIAGNOSTIC` | 4 | ran as asked, but asked for less than the gate: `--cold-only`, `--duration` < 1800, `--concurrency` < 50, no burst, `--rate-per-minute`, `--max-requests`, a class subset |
| `NOT_ESTABLISHED` | 5 | everything measured passes, but the server's pool-timeout count, its peak RSS or the declared cold start (`--fresh-server`) is missing — also when the `--server-metrics` file of a live run is unreadable or malformed (`REFUSED` on stderr, the figures stay unknown) |
| (no verdict) | 0 / 2 | `--dry-run`: nothing sent; 0 when the plan fits the declared limits, 2 when it does not |
| any of the above | as above | `--from-run run.json --server-metrics server.json`: nothing sent; the saved run's findings plus the figures. The run file is trusted as written; 2 if it has no recorded findings or the figures file is malformed |

A run that asked for less than the gate stays `DIAGNOSTIC` even when it also measured a
failure (the failures are listed): the label says the run cannot decide the gate. A short
diagnostic run whose few draws missed a class of the mix also stays `DIAGNOSTIC`; in a
gate-shaped run that is `INVALID`.

The in-process report (no `--target-url`) uses the same codes for three of these verdicts.
`PASS` (0) needs the full offline grid to pass: both rankings, every class, catalog sizes
x1 and x10, the 20–300 ms latency grid, 50 workers and the mixed workload. A run that covers
less (`--classes`, `--rankings`, `--catalog-sizes`, `--latencies-ms`, `--gate-up-to-ms`,
`--concurrency`, `--mixed-calls` below 100) is `DIAGNOSTIC` (4) and lists what it left out. A row
that fails in such a run makes it `FAIL` (1), not `DIAGNOSTIC`: the in-process report has
no partial gate to protect, so a measured failure is reported as one.

The steady-state mix is a seeded, unbounded stream (same seed, same requests; constant
memory), so a soak of any length keeps the mix in the table above. The earlier version drew
from a list of 100,000 calls and crashed at call 100,001 — about a third of the way into a
30-minute, 50-worker run at 300 ms — before the burst and the report.

1. Restart the staging server; add `--dry-run` to the step-3 command, e.g.
   `uv run python scripts/perf/load_report.py --target-url https://<staging> --catalog-size 1 --duration 1800 --concurrency 50 --burst 20 --expected-latency-ms 10 --limit-burst 200 --limit-per-minute 300000 --limit-per-day 10000000 --dry-run`
   (prints the quota arithmetic; refuses production and unmarked hosts, and plans the declared
   limits cannot carry — with the default anonymous limits the gate plan is refused, exit 2).
2. Cold only, after a restart, if wanted separately: `... --cold-only --catalog-size 1 --fresh-server --json cold.json`
   (`DIAGNOSTIC`, exit 4).
3. The gate run, once per catalog size, right after a restart: `... --catalog-size 1` (then `10`) `--duration 1800 --concurrency 50
   --burst 20 --fresh-server --expected-latency-ms 10 --limit-burst 200 --limit-per-minute 300000 --limit-per-day 10000000 --json run.json`
   against an instance that gives the runner its own allowance (declare that allowance; these
   `--limit-*` values are an example sized for a server answering in 10 ms on average). The
   run is unpaced and sends `workers x 60,000 / mean latency in ms` requests a minute, so an
   allowance sized for 300 ms (20,000 a minute, 1,000,000 a day) is reached by any server faster
   than about 90 ms. Reaching `--limit-per-day` stops the run (`INVALID`), as does one HTTP 429.
4. **Collect the two server-side figures over the run window** (the harness cannot see them):
   - *Upstream pool timeouts.* The server logs one structured `upstream_pool_timeout` event
     (fields `work_class`, `pool_timeouts_total`; no URL or request data) per upstream
     connection-pool acquisition timeout. Preferred: pass the server's JSON log covering the
     run with `--server-log server.log`; the harness counts those events inside the run window
     it recorded in `run.json` (`window_utc`, widened by 60 s each side for clock skew, which can
     only add an event, never lose one). By hand: cut the log to the run window and
     `grep -c '"event": "upstream_pool_timeout"' window.log`, or, if one process ran throughout,
     take the last in-window `pool_timeouts_total` minus a reading of that counter taken
     **before** the run started (the last such event before the window; 0 if the log since the
     process started has none). Do **not** subtract the first in-window event's total from the
     last: the counter is incremented before each event is logged, so a single timeout would
     read as zero. Zero is established only by a log that shows the server running across the
     whole window (its records within 60 s of the run's start and of its end) and no event; a
     log rotated or cut mid-run, or an empty, missing or unreadable log, leaves the
     figure unknown (`NOT_ESTABLISHED`), never 0. Give the count once: a `--server-log` and a
     `pool_timeouts` key together are refused.
   - *Peak RSS.* On the staging host, sample the server process's resident set every 10 s for the
     whole run (`ps -o rss= -p <pid>` prints KiB; or the container's memory metric) and take the
     maximum, in MB.
   Write them as `server.json`: `{"peak_rss_mb": 182}` (with `--server-log`), or
   `{"pool_timeouts": 0, "peak_rss_mb": 182}` when the count was made by hand.
5. Combine: `uv run python scripts/perf/load_report.py --from-run run.json --server-log server.log --server-metrics server.json --json final.json`
   (or pass `--server-metrics` to step 3; the file is read after the run). Without it the verdict
   is `NOT_ESTABLISHED`, never `PASS`.
6. Attach `final.json`, the markdown, the server revision and the two figures' sources to the gate
   record. This is **not done**. The harness no longer reads `/admin/metrics` (that endpoint is
   gated by the soak bypass token, which the harness never sends).

## Open question about the existing soak workflow

`.github/workflows/soak.yml` runs a 5.5-hour, 50-concurrency soak against **production**
`mcp.zeeker.sg` using a server-side rate-limit bypass token. The PRD says capacity is verified
with independent test identities or a private harness and that there is **no production bypass**.
I did not change the workflow and the new tool does not use that mechanism; the two should be
reconciled (re-point the workflow at staging or retire the bypass) before the Capacity gate is
claimed.
