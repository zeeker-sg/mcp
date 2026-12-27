"""R18 (second review): a source locator is usable only if its URL authority
is well formed.

Invariant: `locator_url_usable` accepts an absolute http(s) URL only when its
authority is `[userinfo@]host[:port]` with a well-formed host (labels or a
bracketed IPv6 literal) and, whenever a `:` follows the host, a numeric port
in 1-65535. It never rewrites the value and never inspects the path, so
publisher links with spaces in the path stay citable.
"""

from __future__ import annotations

import pytest

from mcp_zeeker.core.citation import citation_locator_missing, locator_url_usable


@pytest.mark.parametrize(
    "value",
    [
        "https://example.test:99999/doc",
        "https://example.test:65536/doc",
        "https://example.test:abc/doc",
        "https://example.test:/doc",
        "https://example.test:",
        "https://example.test:0/doc",
        "https://example.test:-1/doc",
        "https://example.test:+80/doc",
        "https://example.test:８０/doc",  # full-width digits are not a port
        "https://example.test:80:81/doc",
        "https://user:pw@example.test:99999/doc",
        "https://user@example.test:abc/doc",
        "https://user@:443/doc",
        "https://[::1]:99999/doc",
        "https://[::1]:/doc",
        "https://[::1]x/doc",
        "https://[not-an-ip]/doc",
        "https://[::1/doc",
        "https://exa..mple.test/doc",
        "https://.example.test/doc",
        "https://exa<mple.test/doc",
        "https://example.test\\@evil.test/doc",
    ],
)
def test_malformed_authority_is_not_a_locator(value: str) -> None:
    """Invariant (R18): a malformed authority — bad, empty, zero or
    out-of-range port, malformed host — is never a usable locator, so no
    citation or lookup is built from it."""
    assert not locator_url_usable(value)
    assert citation_locator_missing("pdpc", "guidance_by_topic", {"page_url": value})


@pytest.mark.parametrize(
    "value",
    [
        "https://example.test:8080/doc",
        "https://example.test:1/doc",
        "https://example.test:65535/doc",
        "HTTPS://EXAMPLE.TEST:443/doc",
        "Http://example.test/doc",
        "https://user@example.test/doc",
        "https://user:pw@example.test:8443/doc",
        "https://[::1]:8080/doc",
        "https://[2001:db8::1]/doc",
        "https://127.0.0.1:8000/doc",
        "https://example.test./doc",
        "https://my_host.example.test/doc",
        "https://example.test/files/annex b (1 feb 2021).pdf",
        "https://example.test:8443/a path/with spaces?q=a b#frag ment",
    ],
)
def test_well_formed_authority_stays_usable(value: str) -> None:
    """Invariant (R18): a well-formed authority is accepted as stored — an
    upper-case scheme, a valid port, an IPv6 literal with a port, userinfo,
    and spaces in the path are all real link forms."""
    assert locator_url_usable(value)
    assert not citation_locator_missing("pdpc", "guidance_by_topic", {"page_url": value})
