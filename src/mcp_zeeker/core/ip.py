# src/mcp_zeeker/core/ip.py
# Source: 01-RESEARCH.md Pattern G lines 561–600 (paste verbatim, import-path adjusted)
from __future__ import annotations

import ipaddress

from starlette.requests import HTTPConnection

from mcp_zeeker import config


def _forwarded_entry_address(entry: str) -> str:
    """One `X-Forwarded-For` entry as a bare client address.

    Accepts `1.2.3.4`, `1.2.3.4:80`, `2001:db8::b`, `[2001:db8::b]` and
    `[2001:db8::b]:8080`. An unbracketed IPv6 address contains colons, so the
    entry is identified with `ipaddress` rather than by looking for a colon:
    cutting `2001:db8::b` at its last colon (as if it were `host:port`) made
    IPv6 clients that differ only in the last group share a rate-limit bucket.

    A valid address is returned in canonical form (lower case, compressed;
    an IPv4-mapped IPv6 address as the IPv4 address), so one client has one
    spelling whichever way a proxy writes it. Anything that is not an address
    is returned unchanged: no part of it is treated as a port.
    """
    candidate = entry
    if entry.startswith("["):
        # `[v6]` or `[v6]:port`
        end = entry.find("]")
        if end != -1:
            candidate = entry[1:end]
    else:
        host, sep, port = entry.rpartition(":")
        if sep and port.isdigit() and "." in host and ":" not in host:
            # `v4:port` (a bare IPv6 address never has a dotted host part
            # without another colon in it)
            candidate = host
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return entry
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return str(addr.ipv4_mapped)
    return str(addr)


def _forwarded_client(xff: str, depth: int) -> str:
    """The client entry of an `X-Forwarded-For` value, given `depth` trusted
    proxies: entries are read right to left and the trailing `depth` hops are
    dropped. With fewer entries than that, the leftmost one is the client."""
    parts = [_forwarded_entry_address(p.strip()) for p in xff.split(",") if p.strip()]
    if not parts:
        return ""
    if len(parts) <= depth:
        return parts[0]
    return parts[-(depth + 1)]


def client_ip(conn: HTTPConnection) -> str:
    """
    Return the best-guess client IP, given exactly TRUSTED_PROXY_DEPTH
    trusted reverse proxies between us and the public internet.

    Phase 1: TRUSTED_PROXY_DEPTH defaults to 1 (Caddy). Phase 7 may make
    this configurable per RATE-03. We read XFF right-to-left and drop the
    trailing N trusted hops; the remaining rightmost entry is the client.
    """
    depth = getattr(config, "TRUSTED_PROXY_DEPTH", 1)
    xff = conn.headers.get("x-forwarded-for", "")
    if xff:
        # [client, proxy1, proxy2, ...]; the rightmost `depth` entries are
        # trusted. With depth=1 and one trusted hop that has *overwritten*
        # XFF there is a single entry, the client. Same parsing as
        # `client_ip_from_scope`, so the log prefix and the rate-limit key
        # describe the same address.
        return _forwarded_client(xff, depth)
    # No XFF header — fall back to the immediate peer (loopback in our topology)
    return conn.client.host if conn.client else ""


def ip_prefix(ip: str) -> str:
    """OBS-04 / CR-01: validate input via ipaddress.ip_address() and return
    a sanitised prefix or the fixed sentinel "_invalid".

    Inputs that do not parse as a valid IPv4 or IPv6 address (including
    hostile XFF bytes that an attacker might send to poison structured
    logs) are replaced with the literal string "_invalid". This forecloses
    the CR-01 log-injection chain:
        attacker XFF -> client_ip -> ip_prefix -> structlog contextvar
        -> merge_contextvars -> every log line.

    Returns:
        - "" for the empty string (preserves existing "no IP" semantics).
        - "_invalid" for any non-parseable input.
        - "a.b.c" (first 3 octets) for IPv4 (/24 prefix per OBS-04).
        - Canonical /48 network base address string for IPv6 (closes WR-01
          incidentally — the previous naive colon-split produced malformed
          prefixes like "2001:db8:" for zero-compressed addresses).
    """
    if not ip:
        return ""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return "_invalid"
    if isinstance(addr, ipaddress.IPv4Address):
        return ".".join(str(addr).split(".")[:3])
    # IPv6: canonical /48 network address (closes WR-01).
    return str(ipaddress.ip_network(f"{addr.exploded}/48", strict=False).network_address)


def client_ip_from_scope(scope: dict, depth: int) -> str:
    """Raw-ASGI sibling of client_ip() for middleware that operates on Scope.

    Reproduces the right-to-left XFF-parsing semantics of client_ip() but reads
    headers directly from the ASGI scope dict (no HTTPConnection construction).
    Used by RateLimitMiddleware which sits below RequestIdMiddleware in the
    Starlette middleware stack — both layers must agree on the keying IP for
    the bucket lookup and the structlog ip_prefix contextvar to align.

    Args:
        scope: ASGI scope dict; must contain "headers" (list[tuple[bytes,bytes]]).
            Optionally contains "client" (tuple[str, int]) for the TCP peer.
        depth: Number of trusted reverse-proxy hops (config.TRUSTED_PROXY_DEPTH).

    Returns:
        The best-guess client IP string. Empty string when no XFF header AND no
        scope client tuple is available. Caller is responsible for handling the
        empty string (RateLimitMiddleware substitutes "_unknown" for keying).
    """
    headers = {
        k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])
    }
    xff = headers.get("x-forwarded-for", "")
    if xff:
        # Brackets and an optional port are removed per entry; an IPv6
        # address is never cut at a colon (see `_forwarded_entry_address`).
        # With depth=1 and a single Caddy hop that has overwritten XFF there
        # is one entry, the client.
        return _forwarded_client(xff, depth)
    # No XFF header — fall back to the immediate peer (Caddy in production, the
    # ASGITransport in tests).
    client = scope.get("client")
    return client[0] if client else ""


def _normalize_ip_key(ip: str) -> str:
    """Strip matching IPv6 brackets so dict-keying is consistent.

    XFF entries occasionally arrive as `[::1]:8080` or `[::1]`. The rate-limit
    bucket store keys on the bare IP form so a bracketed and an unbracketed
    duplicate of the same IPv6 client share one bucket.
    """
    if not ip:
        return ip
    if ip.startswith("[") and ip.endswith("]"):
        return ip[1:-1]
    return ip
