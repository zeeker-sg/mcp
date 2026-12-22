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


def test_conflicting_database_shows_the_served_licence_not_the_index_licence() -> None:
    """EVID-1: the page must not claim a licence the server does not serve. A
    database whose licence metadata conflicts is served with the non-granting
    fallback (config.LICENSES); the page says the same, and keeps the flag."""
    text = render(config.CATALOG)
    for d in config.CATALOG.databases:
        if d.name not in config.LICENSE_UNCONFIRMED_DATABASES:
            continue
        for c in config.CATALOG.collections:
            if c.database != d.name:
                continue
            section = text.split(f"(`{c.id}`)", 1)[1].split("\n## ", 1)[0]
            served = config.LICENSES[d.name][0]
            assert f"License: {served}" in section
            assert "conflicting" in section
            for name in c.tables:
                assert f"| {served} |" in section.split(f"| `{name}` |", 1)[1].split("\n", 1)[0]
            assert f"[{d.license[0]}]" not in section
            assert f"| {d.license[0]} |" not in section
