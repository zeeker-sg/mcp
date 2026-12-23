"""Client-address parsing for rate-limit keys and the log prefix.

The rate limiter keys its buckets on `client_ip_from_scope`; the request
logger derives `ip_prefix` from `client_ip`. Both read one entry of
`X-Forwarded-For`. An unbracketed IPv6 address contains colons, so it must
not be mistaken for `host:port`: cutting it at the last colon made IPv6
clients that differ only in the last group share one bucket.
"""

from __future__ import annotations

import pytest
from starlette.requests import HTTPConnection

from mcp_zeeker.core.ip import client_ip, client_ip_from_scope, ip_prefix


def _scope(xff: str | None, peer: str = "10.0.0.1") -> dict:
    headers = [(b"content-type", b"application/json")]
    if xff is not None:
        headers.append((b"x-forwarded-for", xff.encode("latin-1")))
    return {
        "type": "http",
        "method": "POST",
        "path": "/mcp/",
        "headers": headers,
        "client": (peer, 443),
    }


# (X-Forwarded-For entry, expected bare client address)
ENTRIES = [
    # IPv6 without brackets: the whole address, never cut at a colon.
    ("2001:db8::b", "2001:db8::b"),
    ("2001:db8::a", "2001:db8::a"),
    ("::1", "::1"),
    ("2001:db8:1:2:3:4:5:6", "2001:db8:1:2:3:4:5:6"),
    # IPv6 in brackets, with and without a port.
    ("[2001:db8::b]:8080", "2001:db8::b"),
    ("[2001:db8::b]", "2001:db8::b"),
    ("[::1]", "::1"),
    # IPv4, with and without a port.
    ("203.0.113.5", "203.0.113.5"),
    ("203.0.113.5:80", "203.0.113.5"),
    # One client, one spelling: upper case and long form collapse.
    ("2001:DB8::B", "2001:db8::b"),
    ("2001:0db8:0000:0000:0000:0000:0000:000b", "2001:db8::b"),
    ("[2001:DB8::B]:443", "2001:db8::b"),
    # An IPv4 client reported in IPv6-mapped form is the same IPv4 client.
    ("::ffff:203.0.113.5", "203.0.113.5"),
    ("[::ffff:203.0.113.5]:80", "203.0.113.5"),
]


@pytest.mark.parametrize(("entry", "expected"), ENTRIES)
def test_rate_limit_key_is_the_whole_client_address(entry: str, expected: str) -> None:
    assert client_ip_from_scope(_scope(entry), depth=1) == expected


@pytest.mark.parametrize(("entry", "expected"), ENTRIES)
def test_log_path_and_rate_limit_path_agree(entry: str, expected: str) -> None:
    scope = _scope(entry)
    assert client_ip(HTTPConnection(scope)) == client_ip_from_scope(scope, depth=1) == expected


def test_ipv6_clients_differing_only_in_the_last_group_are_distinct() -> None:
    a = client_ip_from_scope(_scope("2001:db8::a"), depth=1)
    b = client_ip_from_scope(_scope("2001:db8::b"), depth=1)
    assert a != b


def test_bracketed_and_unbracketed_forms_are_one_client() -> None:
    forms = ["2001:db8::b", "[2001:db8::b]", "[2001:db8::b]:8080", "2001:DB8:0:0:0:0:0:B"]
    assert {client_ip_from_scope(_scope(f), depth=1) for f in forms} == {"2001:db8::b"}


def test_trusted_proxy_depth_still_picks_the_client_entry() -> None:
    # <client>, <trusted proxy>: depth 1 drops the rightmost hop.
    scope = _scope("2001:db8::b, 10.0.0.1")
    assert client_ip_from_scope(scope, depth=1) == "2001:db8::b"
    assert client_ip(HTTPConnection(scope)) == "2001:db8::b"
    # A spoofed leading entry is ignored: only the entry before the proxy counts.
    scope = _scope("198.51.100.9, [2001:db8::b]:443, 10.0.0.1")
    assert client_ip_from_scope(scope, depth=1) == "2001:db8::b"


def test_no_forwarded_header_falls_back_to_the_peer() -> None:
    assert client_ip_from_scope(_scope(None, peer="2001:db8::b"), depth=1) == "2001:db8::b"
    assert client_ip_from_scope(_scope(None, peer="203.0.113.5"), depth=1) == "203.0.113.5"


@pytest.mark.parametrize(
    "entry",
    ["not-an-ip", "evil:1", "host.example:80", "1.2.3.4:notaport", "[unterminated", "999.1.1.1:80"],
)
def test_an_entry_that_is_not_an_address_is_kept_whole(entry: str) -> None:
    """Junk is not an address, so no part of it is treated as a port. It is
    used as given: the same junk is always the same key, and the log prefix
    for it stays the fixed `_invalid` sentinel."""
    scope = _scope(entry)
    key = client_ip_from_scope(scope, depth=1)
    assert key == entry
    assert client_ip(HTTPConnection(scope)) == key
    assert ip_prefix(key) == "_invalid"


@pytest.mark.parametrize(
    ("entry", "prefix"),
    [
        ("203.0.113.5:80", "203.0.113"),
        ("[2001:db8:aa::b]:8080", "2001:db8:aa::"),
        ("2001:db8:aa::b", "2001:db8:aa::"),
    ],
)
def test_log_prefix_is_derived_from_the_parsed_address(entry: str, prefix: str) -> None:
    """A port or brackets used to make the log prefix `_invalid`."""
    assert ip_prefix(client_ip(HTTPConnection(_scope(entry)))) == prefix


async def test_two_ipv6_clients_get_two_buckets(rate_limiter, bucket_store) -> None:
    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg: dict) -> None:
        pass

    for entry in ("2001:db8::a", "2001:db8::b", "[2001:db8::b]:8080", "2001:DB8::B"):
        await rate_limiter(_scope(entry), receive, send)

    assert sorted(bucket_store.keys()) == ["2001:db8::a", "2001:db8::b"]
