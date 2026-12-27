"""CAT-2: directory cursors are bound to revision, view, filter, limit and position."""

from __future__ import annotations

import base64

import pytest
from fastmcp.exceptions import ToolError

from mcp_zeeker.core.cursor import (
    canonical_directory_shape,
    canonical_shape_str,
    decode_cursor,
    decode_directory_cursor,
    encode_cursor,
    encode_directory_cursor,
)

SHAPE = canonical_directory_shape("rev.1", "collections", "zebra", 10)


def test_round_trip():
    assert decode_directory_cursor(encode_directory_cursor(SHAPE, "c009"), SHAPE) == "c009"


@pytest.mark.parametrize(
    "other",
    [
        canonical_directory_shape("rev.2", "collections", "zebra", 10),
        canonical_directory_shape("rev.1", "databases", "zebra", 10),
        canonical_directory_shape("rev.1", "collections", "other", 10),
        canonical_directory_shape("rev.1", "collections", None, 10),
        canonical_directory_shape("rev.1", "collections", "zebra", 11),
    ],
)
def test_any_shape_change_is_rejected(other):
    cursor = encode_directory_cursor(SHAPE, "c009")
    with pytest.raises(ToolError, match="^invalid_cursor"):
        decode_directory_cursor(cursor, other)


def test_position_is_covered_by_the_digest():
    raw = base64.urlsafe_b64decode(encode_directory_cursor(SHAPE, "c009") + "==").decode()
    digest, _ = raw.split("|", 1)
    forged = base64.urlsafe_b64encode(f"{digest}|c089".encode()).rstrip(b"=").decode()
    with pytest.raises(ToolError, match="^invalid_cursor"):
        decode_directory_cursor(forged, SHAPE)


def test_query_table_cursors_and_directory_cursors_never_cross():
    qt_shape = canonical_shape_str("zeeker-judgements", "judgments", None, [], None)
    with pytest.raises(ToolError, match="^invalid_cursor"):
        decode_directory_cursor(encode_cursor(qt_shape, "c009"), SHAPE)
    with pytest.raises(ToolError, match="^invalid_cursor"):
        decode_cursor(encode_directory_cursor(SHAPE, "c009"), qt_shape)


@pytest.mark.parametrize("bad", ["", "a" * 513, "!!!", "é", "\udc80", "QUJD"])
def test_garbage_is_malformed_and_never_echoed(bad):
    with pytest.raises(ToolError) as exc:
        decode_directory_cursor(bad, SHAPE)
    assert str(exc.value).startswith("invalid_cursor")
    assert bad == "" or bad not in str(exc.value)
