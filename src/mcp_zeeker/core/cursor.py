"""
qhash cursor encode / decode / canonical-shape helper — D3-03 (Plan 03-03).

This module is the SOLE producer of opaque pagination cursors used by
`query_table`. Every cursor encodes (1) an 8-byte BLAKE2b digest of the
canonical request shape and (2) the upstream Datasette `_next` token, joined
by `|` and url-safe base64-encoded. Cursor reuse with a changed request shape
(sort / filters / columns) decodes to a digest mismatch and is rejected with
`ToolError("invalid_cursor: cursor does not match current request shape")`
BEFORE any upstream call is issued.

Security properties (auditable by inspection):
- NO IO — pure functions. No httpx, no DatasetteClient access.
- The qhash is NOT a security primitive. It is a single-purpose detector of
  shape-changed cursor reuse. A tampering attacker still cannot violate
  Datasette's parameterized SQL boundary — the decoded `next` token flows
  through httpx URL-encoding and Datasette's own validation downstream.
- ToolError messages are FIXED LITERALS — no f-string interpolation of cursor
  contents (T-03-12 / INJ-05). The three strings the module ever raises are:
    "invalid_cursor: cursor is malformed"
    "invalid_cursor: cursor does not match current request shape"
    "invalid_cursor: keyset cursor is malformed"   # NEW (Phase 5 / D5-07)
  The keyset variant reuses the locked `invalid_cursor` code (D3-12 / WR-02 —
  message-suffix disambiguation; no new error code introduced).
- The `|` separator between digest and `_next` is safe: live-probe verification
  in 03-RESEARCH confirmed Datasette tilde-encodes ASCII `|` to `~7C` in its
  emitted next tokens, so split-on-first-`|` is unambiguous.

References: D3-03 (cursor format), D3-12 (Pagination extension), 03-RESEARCH
§"Datasette Pagination Cursor" + §"Pattern 4".
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

from fastmcp.exceptions import ToolError


def canonical_shape_str(
    database: str,
    table: str,
    sort: str | None,
    filters: list[Any] | None,
    columns: list[str] | None,
) -> str:
    """Return a stable JSON serialization of the request shape (D3-03).

    The serialization is deterministic with respect to filter order and column
    order so an LLM can reorder filter clauses (or pass columns in a different
    order) on the follow-up paginated call without invalidating the cursor.

    Args:
        database: target database name (preserved as-is).
        table: target table name (preserved as-is).
        sort: sort spec — `"col"` ASC, `"-col"` DESC, or None. Leading `-` is
            preserved in the canonical shape so ASC and DESC pagination
            produce distinct cursors (a desired invariant — switching sort
            direction MUST invalidate any in-flight cursor).
        filters: list of Filter pydantic models or plain dicts. Sorted by
            (column, op) for stability. `model_dump()` is called on pydantic
            instances; plain dicts pass through unchanged.
        columns: explicit column allow-list or None. Sorted when non-None;
            `None` preserved verbatim (distinct from `[]` — empty list is
            "explicit no projection" but never reaches this path in practice).

    Returns:
        A compact JSON string (sort_keys=True, no whitespace). The string is
        fed to BLAKE2b in encode_cursor / decode_cursor; it is never exposed
        to the caller.
    """
    shape = {
        "database": database,
        "table": table,
        "sort": sort,
        "filters": sorted(
            [f if isinstance(f, dict) else f.model_dump() for f in (filters or [])],
            key=lambda d: (d["column"], d["op"]),
        ),
        # WR-05: `is not None` (not truthiness) — the docstring promises
        # that `columns=[]` is preserved as an empty list, distinct from
        # `None`. `if columns` would coerce `[]` → False → None,
        # contradicting the contract. `sorted([])` is `[]`, so the
        # truthiness fix preserves the existing empty-list path.
        "columns": sorted(columns) if columns is not None else None,
    }
    return json.dumps(shape, sort_keys=True, separators=(",", ":"))


def encode_cursor(canonical_shape_str_value: str, datasette_next: str) -> str:
    """Encode `datasette_next` under a BLAKE2b shape digest (D3-03).

    Returns a url-safe base64 string with trailing `=` padding stripped (RFC
    4648 §3.2). `decode_cursor` re-pads on the way back.

    The digest is 16 hex characters (BLAKE2b digest_size=8 = 8 bytes = 16 hex
    chars) — small enough to keep the cursor compact, large enough that a
    random cursor has negligible chance of decoding cleanly under any shape.
    """
    digest = hashlib.blake2b(
        canonical_shape_str_value.encode(), digest_size=8
    ).hexdigest()  # 16 hex chars
    raw = f"{digest}|{datasette_next}"
    return base64.urlsafe_b64encode(raw.encode()).rstrip(b"=").decode()


def decode_cursor(cursor: str, canonical_shape_str_value: str) -> str:
    """Decode `cursor`, verifying it matches the current shape (D3-03).

    Returns the unwrapped Datasette `_next` token on success. Raises
    `ToolError("invalid_cursor: ...")` with a fixed-literal message on any
    failure — the cursor contents are NEVER echoed (T-03-12 / INJ-05).

    Failure modes:
        malformed → "invalid_cursor: cursor is malformed"
            - not base64
            - decoded bytes are not utf-8
            - decoded string has no `|` separator
            - any other unpacking failure
        mismatch  → "invalid_cursor: cursor does not match current request shape"
            - decoded digest does not match BLAKE2b(canonical_shape_str_value)
    """
    try:
        # base64.urlsafe_b64decode requires multiples of 4; we strip padding
        # on encode, so re-pad here. `-len(cursor) % 4` is 0..3.
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded).decode()
        digest_part, datasette_next = raw.split("|", 1)
    except Exception:  # noqa: BLE001 — any decode failure → malformed
        # `from None` suppresses the original exception chain so cursor contents
        # cannot leak via __cause__ / __context__ (mirror of filter_compiler's
        # numeric-coercion `from None` discipline — T-03-12 / INJ-05).
        raise ToolError("invalid_cursor: cursor is malformed") from None

    expected = hashlib.blake2b(canonical_shape_str_value.encode(), digest_size=8).hexdigest()
    if digest_part != expected:
        raise ToolError("invalid_cursor: cursor does not match current request shape")

    return datasette_next


def encode_keyset_cursor(
    canonical_shape_str_value: str,
    last_order_by_value: int | str,
    last_id: str,
) -> str:
    """Encode a fragment-join keyset cursor (D5-05 / D5-07 / Phase 5).

    Carries `(qhash, last_order_by_value, last_id)` under the same BLAKE2b
    digest + base64 + `|` discipline as `encode_cursor`. The internal payload
    follows Datasette's native `_next` token shape `"<order_by>,<id>"` (comma-
    separated) per 05-RESEARCH §4.3 — Datasette's keyset internally implements
    the `(order_by, id)` tiebreak that FRAG-03 requires, so passing this back
    via `?_next=<payload>` preserves the tiebreak without our handler needing
    to construct manual `<col>__gt=<value>` clauses (manual `__gt=` would lose
    the id tiebreak per RESEARCH §4.3 / Probe 4c).

    All three current `order_by` columns are INTEGER per RESEARCH Probe 4b
    (`ordinal`, `fragment_order`, `sequence`); Datasette's `_next` accepts the
    stringified form correctly. `last_id` is the fragment table's primary
    key — a TEXT composite like "66e73dfa5db4_0099" per RESEARCH §4.4.

    FRAG-02 invariant: the cursor encodes ONLY `(last_order_by_value, last_id)`
    on the fragment side — parent_pk is NEVER part of the cursor. parent_pk is
    re-resolved each continuation call via ParentPKCache (D5-06).
    """
    digest = hashlib.blake2b(
        canonical_shape_str_value.encode(), digest_size=8
    ).hexdigest()  # 16 hex chars
    raw = f"{digest}|{last_order_by_value},{last_id}"
    return base64.urlsafe_b64encode(raw.encode()).rstrip(b"=").decode()


def decode_keyset_cursor(
    cursor: str,
    canonical_shape_str_value: str,
) -> tuple[str, str]:
    """Decode a keyset cursor, verifying it matches the current shape (D5-07).

    Returns `(last_order_by_value, last_id)` as strings (caller coerces if
    needed; Datasette's `_next` accepts the string form per RESEARCH §4.3).

    Failure modes — fixed-literal messages, NO f-string interpolation of
    cursor contents (T-03-12 / INJ-05). Locked catalog code `invalid_cursor`
    re-used per D3-12 / WR-02:
        malformed → "invalid_cursor: keyset cursor is malformed"  # NEW (D5-07)
            - not base64
            - decoded bytes are not utf-8
            - decoded string has no `|` separator
            - post-`|` payload has no `,` separator
            - any other unpacking failure
        mismatch  → "invalid_cursor: cursor does not match current request shape"
            - decoded digest does not match BLAKE2b(canonical_shape_str_value)
            - REUSES Phase 3's existing fixed literal verbatim (locked-catalog
              discipline; no new shape-drift message — D5-07)
    """
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded).decode()
        digest_part, payload = raw.split("|", 1)
        last_order_by_value, last_id = payload.split(",", 1)
    except Exception:  # noqa: BLE001 — any decode failure → malformed
        # `from None` suppresses the original exception chain so cursor contents
        # cannot leak via __cause__ / __context__ (T-03-12 / INJ-05).
        raise ToolError("invalid_cursor: keyset cursor is malformed") from None

    expected = hashlib.blake2b(canonical_shape_str_value.encode(), digest_size=8).hexdigest()
    if digest_part != expected:
        raise ToolError("invalid_cursor: cursor does not match current request shape")

    return last_order_by_value, last_id


# ---------------------------------------------------------------------------
# Collection-directory cursors (CAT-2) — a sibling of the query_table cursor.
# ---------------------------------------------------------------------------

_DIRECTORY_CURSOR_MAX_CHARS = 512


def canonical_directory_shape(revision: str, view: str, q: str | None, limit: int) -> str:
    """Stable JSON of the directory request shape a cursor is bound to.

    `q` must already be normalised (trimmed, casefolded) by the caller so
    `"ZEBRA "` and `"zebra"` share cursors. The `kind` marker keeps this shape
    disjoint from every `canonical_shape_str` (query_table) shape, so a
    query_table cursor can never validate here, nor the reverse.
    """
    shape = {
        "kind": "collection-directory",
        "revision": revision,
        "view": view,
        "q": q,
        "limit": limit,
    }
    return json.dumps(shape, sort_keys=True, separators=(",", ":"))


def _directory_digest(canonical_shape_str_value: str, last_id: str) -> str:
    material = f"{canonical_shape_str_value}\x00{last_id}"
    return hashlib.blake2b(material.encode(), digest_size=8).hexdigest()


def encode_directory_cursor(canonical_shape_str_value: str, last_id: str) -> str:
    """Encode the last collection id of a page.

    Unlike `encode_cursor` the digest also covers the position, so a cursor whose
    position was altered (or mangled in transit) is rejected, not silently
    followed. The digest is an error detector, not a security primitive: the
    directory is static, public, read-only data.
    """
    raw = f"{_directory_digest(canonical_shape_str_value, last_id)}|{last_id}"
    return base64.urlsafe_b64encode(raw.encode()).rstrip(b"=").decode()


def decode_directory_cursor(cursor: str, canonical_shape_str_value: str) -> str:
    """Return the last collection id the cursor was issued after.

    Every failure — empty, oversized, not base64, wrong shape (other revision,
    view, filter or limit; a query_table cursor), altered position — raises a
    fixed-literal `invalid_cursor` ToolError that never echoes the cursor.
    """
    if not cursor or len(cursor) > _DIRECTORY_CURSOR_MAX_CHARS:
        raise ToolError("invalid_cursor: cursor is malformed")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded).decode()
        digest_part, last_id = raw.split("|", 1)
    except Exception:  # noqa: BLE001 — any decode failure → malformed
        raise ToolError("invalid_cursor: cursor is malformed") from None
    if not last_id:
        raise ToolError("invalid_cursor: cursor is malformed")
    if digest_part != _directory_digest(canonical_shape_str_value, last_id):
        raise ToolError("invalid_cursor: cursor does not match current request shape")
    return last_id
