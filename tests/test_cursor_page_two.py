"""The offline mock upstream must prove a cursor advances to the *right* page (review 19).

At 3171d2f's frozen golden, page two is page one minus its continuation, so a wrong decoded
``_next`` token would still pass. The mock now accepts only the exact continuation page one
handed out, and a separate fixture carries distinct page-two rows.
"""

from __future__ import annotations

import base64

import httpx

from tests.perf.harness import legacy_env, run_calls

ARGS = {"database": "pdpc", "table": "enforcement_decisions", "limit": 2}
PATH = "/pdpc/enforcement_decisions.json"


def _titles(rec: dict) -> list[str]:
    return [r["title"] for r in rec["structured_content"]["data"]]


def _swap_token(cursor: str, new_token: str) -> str:
    """Keep the shape digest of a genuine cursor but point it at another upstream token."""
    raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    digest, _, _ = raw.partition("|")
    return base64.urlsafe_b64encode(f"{digest}|{new_token}".encode()).rstrip(b"=").decode()


async def test_cursor_walks_page_one_to_distinct_page_two():
    async with legacy_env(distinct_page_two=True) as env:
        recs = await run_calls(
            env.client,
            (("query_table", ARGS), ("query_table", {**ARGS, "cursor": "$cursor"})),
        )
    one, two = recs
    assert not one["is_error"] and not two["is_error"], (one, two)
    assert one["structured_content"]["pagination"]["next_cursor"]
    assert _titles(two) == [
        "Voluntary Undertaking by Synthetic Page Two Alpha Pte Ltd",
        "Voluntary Undertaking by Synthetic Page Two Beta Pte Ltd",
    ]
    assert not set(_titles(one)) & set(_titles(two)), "page two must not repeat page one's rows"
    assert two["structured_content"]["pagination"]["next_cursor"] is None
    assert env.upstream.unexpected_next == []


async def test_default_mock_keeps_the_frozen_second_page_shape():
    """Without the distinct fixture the legacy golden's page-two shape is unchanged."""
    async with legacy_env() as env:
        one, two = await run_calls(
            env.client,
            (("query_table", ARGS), ("query_table", {**ARGS, "cursor": "$cursor"})),
        )
    assert _titles(one) == _titles(two)
    assert env.upstream.unexpected_next == []


async def test_corrupted_continuation_token_is_caught_not_served():
    async with legacy_env(distinct_page_two=True) as env:
        (one,) = await run_calls(env.client, (("query_table", ARGS),))
        good = one["structured_content"]["pagination"]["next_cursor"]
        bad = _swap_token(good, "999")
        (two,) = await run_calls(env.client, (("query_table", {**ARGS, "cursor": bad}),))
    assert two["is_error"], "a wrong upstream token must not return a page"
    assert env.upstream.unexpected_next == [(PATH, "999")]


async def test_mock_serves_only_the_exact_continuation_token():
    """Direct probe of the handler: the token page one handed out is served, any other is not."""
    async with legacy_env() as env:
        ok = await env.upstream(httpx.Request("GET", f"http://x{PATH}?_shape=objects&_next=2"))
        bad = await env.upstream(httpx.Request("GET", f"http://x{PATH}?_shape=objects&_next=3"))
    assert ok.status_code == 200 and bad.status_code == 400
    assert env.upstream.unexpected_next == [(PATH, "3")]
