"""
SAFE-1 / matrix row 11 — hidden keys, proxy and origin rules, the shared anonymous
limits across every MCP surface (burst, sustained, daily, 429 recovery, eviction), the
liveness probe, and no private-registry access while SERVING.

Limits are driven through the production routes and middleware order
(tests/_served_app.py `make_app`) on an injectable clock: no test sleeps. Existing
unit coverage of the token-bucket arithmetic lives in tests/test_rate_limit.py; this
file proves the same limits hold end-to-end across surfaces.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mcp_zeeker import config
from mcp_zeeker.core.middleware import rate_limit as rl
from mcp_zeeker.core.middleware.rate_limit import RateLimitMiddleware
from tests._served_app import LEGACY, make_app, parse, rpc_request, served

ROOT = Path(__file__).resolve().parent.parent
GOLDEN_429 = json.loads(
    (ROOT / "tests/fixtures/contract/legacy_3171d2f/errors/rate_limited.json").read_text()
)

# ---------------------------------------------------------------------------
# Hidden keys: withheld / upstream-hidden / `_`-prefixed names
# ---------------------------------------------------------------------------

DB = "zeeker-judgements"
HIDDEN_TABLES = ["_zeeker_schemas", "_zeeker_updates", "judgments_fts", "judgments_fts_idx"]
HIDDEN_COLUMNS = ["id", "rowid", "_rowid_", "_search", "_sort", "_col", "_next", "judgments_fts"]
MISSING_TABLE = "zz_no_such_table"
MISSING_COLUMN = "zz_no_such_column"


def _table_calls(table: str) -> list[tuple[str, dict]]:
    return [
        ("describe_table", {"database": DB, "table": table}),
        ("query_table", {"database": DB, "table": table}),
        ("fetch", {"database": DB, "table": table, "url": "https://x"}),
    ]


def _column_calls(col: str) -> list[tuple[str, dict]]:
    base = {"database": DB, "table": "judgments"}
    return [
        ("query_table", {**base, "columns": [col]}),
        ("query_table", {**base, "sort": col}),
        ("query_table", {**base, "sort": f"-{col}"}),
        ("query_table", {**base, "filters": [{"column": col, "op": "exact", "value": "v"}]}),
        ("query_table", {**base, "filters": [{"column": col, "op": "isnull"}]}),
    ]


async def _texts(client, calls):
    out = []
    for tool, args in calls:
        res = await client.call_tool(tool, args, raise_on_error=False)
        assert res.is_error, (tool, args)
        out.append(res.content[0].text)
    return out


@pytest.mark.parametrize("hidden", HIDDEN_TABLES)
async def test_hidden_table_indistinguishable_and_never_logged(hidden, capsys, caplog):
    from tests.perf.harness import legacy_env

    caplog.set_level(logging.DEBUG)
    async with legacy_env() as env:
        got = await _texts(env.client, _table_calls(hidden))
        want = await _texts(env.client, _table_calls(MISSING_TABLE))
        urls = list(env.upstream.paths)
    assert got == want == ["unknown_table: Table not found"] * 3
    # never sent upstream as a table path
    assert not any(f"/{hidden}.json" in p for p in urls), urls
    out = capsys.readouterr().out
    logs = "\n".join(r.getMessage() for r in caplog.records)
    assert hidden not in out and MISSING_TABLE not in out
    assert f"/{hidden}" not in logs


@pytest.mark.parametrize("hidden", HIDDEN_COLUMNS)
async def test_hidden_column_indistinguishable_and_never_forwarded(
    hidden, monkeypatch, capsys, caplog
):
    caplog.set_level(logging.DEBUG)
    async with served(monkeypatch) as (client, up):
        texts_hidden, texts_missing = [], []
        for calls, sink in (
            (_column_calls(hidden), texts_hidden),
            (_column_calls(MISSING_COLUMN), texts_missing),
        ):
            for tool, args in calls:
                headers, body = rpc_request(
                    LEGACY[0], "tools/call", {"name": tool, "arguments": args}
                )
                msg = parse(await client.post("/mcp/", headers=headers, content=body))
                assert msg["result"]["isError"], (tool, args)
                text = msg["result"]["content"][0]["text"]
                sink.append(text.split(" [request_id:")[0])
    assert texts_hidden == texts_missing
    assert set(texts_hidden) == {"unknown_column: Column not found"}
    for url in up.urls:
        assert (
            f"{hidden}__" not in url
            and f"_col={hidden}" not in url
            and f"_sort={hidden}" not in url
        )
    out = capsys.readouterr().out
    assert f'"{hidden}"' not in out
    assert MISSING_COLUMN not in out


@pytest.mark.parametrize("key", ["_search", "_sort", "_meta", "_shape", "_col", "__class__"])
async def test_underscore_argument_names_are_unknown_arguments(key):
    from tests.perf.harness import legacy_env

    async with legacy_env() as env:
        for tool, args in (
            ("query_table", {"database": DB, "table": "judgments", key: "x"}),
            ("search", {"query": "appeal", key: "x"}),
            ("list_tables", {"database": DB, key: "x"}),
        ):
            res = await env.client.call_tool(tool, args, raise_on_error=False)
            assert res.is_error and res.content[0].text == "invalid_query: unknown argument"
        assert not any(key in p for p in env.upstream.paths)


async def test_tool_call_log_fields_only_hold_validated_names(monkeypatch, capsys):
    """tool_call never binds a caller-supplied database/table (locked LOG_FIELDS keep
    the keys; values come only from validated public names or are absent)."""
    async with served(monkeypatch) as (client, _up):
        for args in (
            {"database": "ZZ_HOSTILE_DB", "table": "judgments"},
            {"database": DB, "table": "ZZ_HOSTILE_TABLE"},
        ):
            headers, body = rpc_request(
                LEGACY[0], "tools/call", {"name": "describe_table", "arguments": args}
            )
            await client.post("/mcp/", headers=headers, content=body)
    out = capsys.readouterr().out
    assert "ZZ_HOSTILE" not in out
    calls = [json.loads(line) for line in out.splitlines() if '"tool_call"' in line]
    assert calls and all(c["tool"] == "describe_table" for c in calls)
    assert all(set(c) <= set(config.LOG_FIELDS) | {"event", "level", "timestamp"} for c in calls)


# ---------------------------------------------------------------------------
# Proxy headers and origin
# ---------------------------------------------------------------------------


def _limiter_of(app) -> RateLimitMiddleware:
    node = app.middleware_stack
    while node is not None and not isinstance(node, RateLimitMiddleware):
        node = getattr(node, "app", None)
    assert node is not None
    return node


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0
        self.utc = datetime(2026, 3, 3, 12, 0, tzinfo=UTC)

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()

    class _DT(datetime):
        @classmethod
        def now(cls, tz=None):
            return c.utc

    monkeypatch.setattr(rl, "datetime", _DT)
    return c


# A mix of every MCP surface: tools/call (data + directory), tools/list, prompts/*,
# resources/*. The limiter never reads the body, so all draw from one bucket.
SURFACES = [
    ("tools/call", {"name": "list_databases", "arguments": {"view": "collections"}}),
    ("tools/list", {}),
    ("prompts/get", {"name": "search_cookies", "arguments": {"query": "q"}}),
    ("prompts/list", {}),
    ("resources/list", {}),
    ("resources/templates/list", {}),
    ("resources/read", {"uri": "zeeker://x"}),
    ("tools/call", {"name": "describe_table", "arguments": {"database": DB, "table": "judgments"}}),
]


async def _hit(client, xff, i=0, **extra_headers):
    method, params = SURFACES[i % len(SURFACES)]
    headers, body = rpc_request(LEGACY[0], method, params)
    headers.update({"x-forwarded-for": xff, **extra_headers})
    return await client.post("/mcp/", headers=headers, content=body)


async def test_bucket_is_keyed_on_the_proxy_supplied_client_ip(monkeypatch, clock):
    """Production Caddy OVERWRITES X-Forwarded-For with the peer IP
    (Caddyfile.prod `header_up X-Forwarded-For {remote_ip}`), so the app sees one
    entry. One client drains one bucket whatever surface it calls; a different
    client IP has its own bucket."""
    app = make_app(clock)
    async with served(monkeypatch, app=app) as (client, _up):
        statuses = [
            (await _hit(client, "198.51.100.20", i)).status_code
            for i in range(config.RATE_BURST + 1)
        ]
        other = (await _hit(client, "198.51.100.21")).status_code
    assert statuses[:-1].count(429) == 0 and statuses[-1] == 429
    assert other == 200


def test_multi_hop_xff_uses_the_trusted_depth():
    """Pins the depth rule: with TRUSTED_PROXY_DEPTH=1 and an APPENDED header the
    second-from-right entry is used. This is why the proxy must overwrite the
    header (a deployment requirement recorded in docs/rate-limits.md)."""
    from mcp_zeeker.core.ip import client_ip_from_scope

    scope = {"headers": [(b"x-forwarded-for", b"10.9.9.9, 1.1.1.1, 198.51.100.20")]}
    assert client_ip_from_scope(scope, 1) == "1.1.1.1"


@pytest.mark.parametrize(
    "xff",
    [
        "garbage-not-an-ip",
        "2001:db8:85a3::8a2e:370:7334",
        "[2001:db8::7]:443",
        ", ".join(f"203.0.113.{i}" for i in range(200)) + ", 198.51.100.99",
        "x" * 5000,
    ],
    ids=["garbage", "ipv6", "ipv6-bracket-port", "200-hops", "5KB"],
)
async def test_logs_carry_only_the_ip_prefix(monkeypatch, clock, capsys, caplog, xff):
    caplog.set_level(logging.DEBUG)
    app = make_app(clock)
    async with served(monkeypatch, app=app) as (client, _up):
        resp = await _hit(client, xff)
        assert resp.headers.get("x-request-id")
        _limiter_of(app)  # stack built
        for _ in range(config.RATE_BURST + 1):  # reach a 429 log line too
            last = await _hit(client, xff)
    out = capsys.readouterr().out
    logs = "\n".join(r.getMessage() for r in caplog.records)
    events = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    assert events
    for ev in events:
        prefix = ev.get("ip_prefix")
        assert prefix is None or len(prefix) <= 64
    full_ips = [p.strip().strip("[]").split("]")[0] for p in xff.split(",")]
    for ip in full_ips:
        if ip.count(".") == 3 or ip.count(":") >= 2:
            assert ip not in out and ip not in logs, ip
    assert "x" * 100 not in out and "x" * 100 not in logs
    assert last.status_code == 429


def test_trusted_proxy_depth_two_keys_on_second_from_right(monkeypatch):
    from mcp_zeeker.core.ip import client_ip_from_scope

    scope = {"headers": [(b"x-forwarded-for", b"9.9.9.9, 198.51.100.5, 10.0.0.2")]}
    assert client_ip_from_scope(scope, 1) == "198.51.100.5"
    assert client_ip_from_scope(scope, 2) == "9.9.9.9"
    monkeypatch.setattr(config, "TRUSTED_PROXY_DEPTH", 2)
    limiter = RateLimitMiddleware(
        None,
        burst=1,
        sustained_per_second=1,
        daily_limit=10,
        store_cap=10,
        idle_ttl_seconds=900,
    )
    assert limiter._depth == 2


@pytest.mark.parametrize("origin", ["https://evil.example", "null", "https://claude.ai.evil"])
async def test_foreign_origin_rejected_without_echo(monkeypatch, origin, capsys):
    async with served(monkeypatch) as (client, up):
        headers, body = rpc_request(LEGACY[0], "tools/list")
        headers["origin"] = origin
        resp = await client.post("/mcp/", headers=headers, content=body)
    assert resp.status_code == 403
    assert resp.json() == {"error": "origin_not_allowed"}
    assert resp.headers.get("x-request-id")
    out = capsys.readouterr().out
    assert origin not in resp.text
    if origin != "null":  # "null" is also JSON null in every log line
        assert origin not in out
    assert up.urls == []


# ---------------------------------------------------------------------------
# Shared limits across every surface
# ---------------------------------------------------------------------------


def _assert_429(resp, retry_after: int) -> None:
    assert resp.status_code == 429
    rid = resp.headers["x-request-id"]
    gold = GOLDEN_429["body"]["error"]
    # byte-for-byte, in the server's key order (the golden file stores keys sorted)
    expected = {
        "error": {
            "code": gold["code"],
            "message": gold["message"],
            "retry_after_seconds": retry_after,
            "request_id": rid,
        }
    }
    assert resp.content == json.dumps(expected).encode()
    assert set(resp.json()["error"]) == set(gold)
    assert resp.headers["retry-after"] == str(retry_after)
    assert resp.headers["content-type"] == GOLDEN_429["content_type"]


async def test_burst_is_shared_across_all_surfaces_and_recovers(monkeypatch, clock):
    app = make_app(clock)
    ip = "198.51.100.31"
    async with served(monkeypatch, app=app) as (client, up):
        for i in range(config.RATE_BURST):
            assert (await _hit(client, ip, i)).status_code == 200, SURFACES[i % len(SURFACES)]
        for i in range(len(SURFACES)):  # every surface is now refused
            _assert_429(await _hit(client, ip, i), 1)
        # 429 recovery: after Retry-After seconds the same client succeeds again.
        clock.t += 1
        assert (await _hit(client, ip, 0)).status_code == 200
        _assert_429(await _hit(client, ip, 1), 1)
        # /healthz from loopback (how the platform probes liveness) is never
        # limited and never calls upstream, even with upstream down.
        up.failures.update({p: 500 for p in ("/-/metadata.json", f"/{DB}.json")})
        before = len(up.urls)
        for _ in range(3 * config.RATE_BURST):
            hz = await client.get("/healthz")
            assert hz.status_code == 200 and hz.json() == {"status": "ok"}
            assert hz.headers.get("x-request-id")
        assert len(up.urls) == before


async def test_sustained_sixty_per_minute_across_surfaces(monkeypatch, clock):
    app = make_app(clock)
    ip = "198.51.100.32"
    async with served(monkeypatch, app=app) as (client, _up):
        for i in range(config.RATE_BURST):
            assert (await _hit(client, ip, i)).status_code == 200
        allowed = 0
        for second in range(60):
            clock.t += 1
            assert (await _hit(client, ip, second)).status_code == 200
            allowed += 1
            _assert_429(await _hit(client, ip, second + 1), 1)
        assert allowed == 60 == round(config.RATE_SUSTAINED_PER_SECOND * 60)


async def test_daily_limit_and_utc_rollover(monkeypatch, clock):
    app = make_app(clock)
    ip = "198.51.100.33"
    async with served(monkeypatch, app=app) as (client, _up):
        assert (await _hit(client, ip)).status_code == 200
        bucket = _limiter_of(app)._store[ip]
        bucket.daily_count = config.RATE_DAILY_LIMIT - 1  # fast-forward the day
        clock.t += 5
        assert (await _hit(client, ip, 1)).status_code == 200
        clock.t += 5  # tokens available: refusal is the daily ceiling
        to_midnight = 12 * 3600
        _assert_429(await _hit(client, ip, 2), to_midnight)
        # idle past the 15-minute TTL on the same day: still locked
        clock.t += config.RATE_IDLE_TTL_SECONDS + 60
        clock.utc = clock.utc.replace(hour=13)
        _limiter_of(app)._last_sweep_ts = 0.0
        assert (await _hit(client, "198.51.100.250", 3)).status_code == 200  # triggers a sweep
        assert (await _hit(client, ip, 3)).status_code == 429
        # UTC rollover: the next day the same client succeeds again
        clock.utc = datetime(2026, 3, 4, 0, 0, 1, tzinfo=UTC)
        clock.t += 1
        assert (await _hit(client, ip, 4)).status_code == 200


async def test_idle_eviction_cannot_reset_a_partly_used_daily_counter(monkeypatch, clock):
    """A client part-way through its daily allowance must not get a fresh 5,000 by
    going quiet past the 15-minute idle TTL (its bucket would be swept and
    re-created with daily_count=0)."""
    app = make_app(clock)
    ip = "198.51.100.34"
    async with served(monkeypatch, app=app) as (client, _up):
        assert (await _hit(client, ip)).status_code == 200
        limiter = _limiter_of(app)
        limiter._store[ip].daily_count = 4000
        clock.t += config.RATE_IDLE_TTL_SECONDS + 1
        limiter._last_sweep_ts = 0.0
        assert (await _hit(client, "198.51.100.251")).status_code == 200  # sweep runs
        assert ip in limiter._store, "idle sweep evicted a bucket with today's count"
        assert limiter._store[ip].daily_count == 4000
        # the next day it is sweepable again
        clock.utc = datetime(2026, 3, 4, 0, 0, 1, tzinfo=UTC)
        clock.t += config.RATE_IDLE_TTL_SECONDS + 1
        limiter._last_sweep_ts = 0.0
        assert (await _hit(client, "198.51.100.252")).status_code == 200
        assert ip not in limiter._store


def _advance(clock, seconds: float) -> None:
    """Move the monotonic AND the UTC clock together, as real time does."""
    clock.t += seconds
    clock.utc += timedelta(seconds=seconds)


async def _sweep_now(client, limiter, xff: str) -> None:
    """Make the next request run the idle sweep (a bystander's request)."""
    limiter._last_sweep_ts = float("-inf")
    assert (await _hit(client, xff)).status_code == 200


async def test_evening_idle_sweep_keeps_todays_count_and_lockout(monkeypatch, clock):
    """Review comment 4. Buckets last used at 18:00 UTC have been idle four hours
    at 22:00, when only two hours remain to midnight. Neither the 4,000-request
    bucket nor the locked 5,000-request bucket may be swept: both belong to
    today. (Both clocks advance together — the earlier tests moved one at a time.)"""
    clock.utc = datetime(2026, 3, 3, 18, 0, tzinfo=UTC)
    app = make_app(clock)
    partial, locked = "198.51.100.40", "198.51.100.41"
    async with served(monkeypatch, app=app) as (client, _up):
        assert (await _hit(client, partial)).status_code == 200
        limiter = _limiter_of(app)  # the middleware stack is built on first use
        assert (await _hit(client, locked)).status_code == 200
        limiter._store[partial].daily_count = 4000
        limiter._store[locked].daily_count = config.RATE_DAILY_LIMIT - 1
        _advance(clock, 1)
        assert (await _hit(client, locked, 1)).status_code == 200  # the 5,000th
        _advance(clock, 1)
        _assert_429(await _hit(client, locked, 2), 6 * 3600 - 2)

        # the 15-minute pause PR #65 fixed: still kept
        _advance(clock, config.RATE_IDLE_TTL_SECONDS + 60)
        await _sweep_now(client, limiter, "198.51.100.252")
        assert {partial, locked} <= set(limiter._store)

        # 22:00: idle four hours, two hours left in the UTC day
        _advance(clock, (datetime(2026, 3, 3, 22, 0, tzinfo=UTC) - clock.utc).total_seconds())
        await _sweep_now(client, limiter, "198.51.100.253")
        assert partial in limiter._store, "evening sweep reset a same-day count"
        assert locked in limiter._store, "evening sweep lifted a same-day lockout"
        assert limiter._store[partial].daily_count == 4000
        _assert_429(await _hit(client, locked, 3), 2 * 3600)
        assert (await _hit(client, partial, 4)).status_code == 200
        assert limiter._store[partial].daily_count == 4001


async def test_first_sweep_after_midnight_frees_yesterdays_buckets(monkeypatch, clock):
    """After the UTC date changes, yesterday's count and lockout pin nothing:
    an idle bucket may be swept, and whether swept or not the client starts the
    new day with a fresh allowance."""
    clock.utc = datetime(2026, 3, 3, 22, 0, tzinfo=UTC)
    app = make_app(clock)
    idle, recent = "198.51.100.42", "198.51.100.43"
    async with served(monkeypatch, app=app) as (client, _up):
        assert (await _hit(client, idle)).status_code == 200
        limiter = _limiter_of(app)
        limiter._store[idle].daily_count = config.RATE_DAILY_LIMIT
        limiter._store[idle].daily_exceeded = True
        _assert_429(await _hit(client, idle, 1), 2 * 3600)

        _advance(clock, 3600 + 55 * 60)  # 23:55: this request also runs a sweep
        assert (await _hit(client, recent)).status_code == 200
        assert idle in limiter._store, "late-evening sweep lifted a same-day lockout"
        limiter._store[recent].daily_count = config.RATE_DAILY_LIMIT
        limiter._store[recent].daily_exceeded = True

        _advance(clock, 10 * 60)  # 00:05 the next day
        await _sweep_now(client, limiter, "198.51.100.254")
        assert idle not in limiter._store, "idle past the TTL and no longer today's"
        assert recent in limiter._store, "idle 10 minutes: within the standard TTL"
        # Both start the new day fresh.
        assert (await _hit(client, idle, 2)).status_code == 200
        assert (await _hit(client, recent, 3)).status_code == 200
        assert limiter._store[idle].daily_count == 1
        assert limiter._store[recent].daily_count == 1
        assert limiter._store[recent].daily_exceeded is False


def test_store_cap_holds_when_every_bucket_is_pinned_by_todays_count():
    """Pinning keeps same-day buckets out of the IDLE sweep only; the cap is
    still a hard bound. Every bucket here holds today's count (the first is
    locked out at 5,000) and an evening sweep, with both clocks advanced from
    18:00 to 22:00, keeps them all. Then new clients fill the store: at the cap
    the least recently seen buckets go, pinned or not — the idle lockout too,
    which comes back with a fresh allowance (the documented trade-off: it takes
    about RATE_STORE_CAP distinct client keys in one UTC day). The requesting
    client's own new bucket is never the one evicted."""
    t = [0.0]
    cap = 50
    limiter = RateLimitMiddleware(
        None,
        burst=config.RATE_BURST,
        sustained_per_second=config.RATE_SUSTAINED_PER_SECOND,
        daily_limit=config.RATE_DAILY_LIMIT,
        store_cap=cap,
        idle_ttl_seconds=config.RATE_IDLE_TTL_SECONDS,
        time_provider=lambda: t[0],
    )
    utc = datetime(2026, 3, 3, 18, tzinfo=UTC)
    locked = "203.0.113.0"
    limiter._check_bucket(locked, t[0], utc)
    limiter._store[locked].daily_count = config.RATE_DAILY_LIMIT
    limiter._store[locked].daily_exceeded = True
    assert limiter._check_bucket(locked, t[0], utc)[0] is False
    for i in range(1, cap - 1):
        t[0] += 1.0
        limiter._check_bucket(f"203.0.113.{i}", t[0], utc + timedelta(seconds=t[0]))

    # 22:00, both clocks: four hours idle, two left in the day — nothing swept
    t[0] += 4 * 3600
    utc = datetime(2026, 3, 3, 22, tzinfo=UTC)
    before = set(limiter._store)
    limiter._sweep(t[0], utc)
    assert set(limiter._store) == before and locked in before

    for i in range(cap - 1, cap * 4):
        t[0] += 1.0
        me = f"198.51.100.{i}"
        limiter._check_bucket(me, t[0], utc)
        assert len(limiter._store) <= cap
        assert me in limiter._store, "the requesting client's bucket was evicted"
        assert all(
            b.daily_count > 0 and b.daily_date == utc.date() for b in limiter._store.values()
        ), "every bucket is pinned against the idle sweep"
    assert locked not in limiter._store, "LRU at the cap: the least recently seen went"
    allowed, _ = limiter._check_bucket(locked, t[0] + 1, utc)
    assert allowed is True and limiter._store[locked].daily_count == 1


def test_store_cap_eviction_keeps_the_requesting_client():
    """Cap eviction is LRU: the bucket just used is never the one evicted, so a
    client cannot reset its own bucket by making requests."""
    t = [0.0]
    limiter = RateLimitMiddleware(
        None,
        burst=config.RATE_BURST,
        sustained_per_second=config.RATE_SUSTAINED_PER_SECOND,
        daily_limit=config.RATE_DAILY_LIMIT,
        store_cap=20,
        idle_ttl_seconds=config.RATE_IDLE_TTL_SECONDS,
        time_provider=lambda: t[0],
    )
    now = datetime(2026, 3, 3, 12, tzinfo=UTC)
    me = "198.51.100.7"
    for _ in range(config.RATE_BURST):
        t[0] += 0.001
        limiter._check_bucket(me, t[0], now)
    for i in range(200):
        t[0] += 0.001
        limiter._check_bucket(me, t[0], now)  # keep using it while the store churns
        limiter._check_bucket(f"203.0.113.{i}", t[0], now)
        assert me in limiter._store
    allowed, retry = limiter._check_bucket(me, t[0], now)
    assert allowed is False and retry >= 1


# ---------------------------------------------------------------------------
# No private registry access while SERVING
# ---------------------------------------------------------------------------


def test_serving_every_surface_never_imports_or_opens_the_registry(tmp_path):
    """tests/identity/test_boundary_packaging.py proves import + tools/list. This
    drives every tool, both prompts and the resource methods through the real
    stack (offline upstream) under an audit hook."""
    forbidden = tmp_path / "registry-state"
    code = f"""
import asyncio, os, sys
root = {str(forbidden)!r}
def audit(event, args):
    if event == 'open' and args and isinstance(args[0], str) and args[0].startswith(root):
        raise AssertionError('server opened the registry state directory')
    if event == 'import' and args and str(args[0]).startswith('zeeker_identity'):
        raise AssertionError('server imported zeeker_identity')
sys.addaudithook(audit)
from tests.perf.harness import legacy_env, SCENARIOS, ERROR_SCENARIOS, run_calls
async def main():
    async with legacy_env() as env:
        for sc in SCENARIOS:
            await run_calls(env.client, sc.calls)
        for _code, _label, sc in ERROR_SCENARIOS:
            await run_calls(env.client, sc.calls)
        await env.client.call_tool('list_databases', {{'view': 'collections'}})
        for p in ('search_judgements', 'search_cookies'):
            await env.client.get_prompt(p, {{'query': 'q'}})
        await env.client.list_resources()
        await env.client.list_resource_templates()
        try:
            await env.client.read_resource('zeeker://x')
        except Exception:
            pass
asyncio.run(main())
assert not any(n.startswith('zeeker_identity') for n in sys.modules)
print('SERVED-OK')
"""
    env = dict(os.environ, ZEEKER_REGISTRY_DIR=str(forbidden))
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "SERVED-OK" in proc.stdout
    assert not forbidden.exists()


async def test_healthz_through_the_proxy_shares_the_callers_bucket(monkeypatch, clock):
    """FINDING (PR 12, not changed): /healthz is exempt only for loopback peers
    (the platform's own probe). A probe that arrives through the proxy with an
    X-Forwarded-For whose bucket is drained gets the 429 like any other request.
    It still never calls upstream. docs/rate-limits.md states this."""
    app = make_app(clock)
    ip = "198.51.100.35"
    async with served(monkeypatch, app=app) as (client, up):
        for i in range(config.RATE_BURST):
            assert (await _hit(client, ip, i)).status_code == 200
        before = len(up.urls)
        hz = await client.get("/healthz", headers={"x-forwarded-for": ip})
        assert len(up.urls) == before
    _assert_429(hz, 1)
