"""CAT-1: docs/collections.md is generated from the catalog and kept current."""

from __future__ import annotations

from scripts.gen_collections_doc import PAGE, render

from mcp_zeeker import config


def test_collections_page_is_current() -> None:
    assert PAGE.read_text(encoding="utf-8") == render(config.CATALOG), (
        "docs/collections.md is stale: run `uv run python scripts/gen_collections_doc.py`"
    )


def test_collections_page_names_every_collection_and_withheld_route() -> None:
    text = render(config.CATALOG)
    for c in config.CATALOG.collections:
        assert f"(`{c.id}`)" in text
    for w in config.CATALOG.withheld:
        listed = f"`{w.database}.{w.table}`" in text
        assert listed == (w.review.note != "never public"), w.key
    assert config.OPEN_HANSARD_ATTRIBUTION in text
    assert "conflicting" in text  # newsroom license flag is visible to readers
