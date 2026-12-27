"""Synthetic catalogs for the collection-directory tests (CAT-2)."""

from __future__ import annotations

import dataclasses

from mcp_zeeker import config
from mcp_zeeker.core.catalog import (
    Catalog,
    CollectionDecl,
    DatabaseDecl,
    RecordSearch,
    SourceType,
    SummaryOrigin,
    TableDecl,
)


def synthetic_catalog(count: int = 90, revision: str = "syn.1") -> Catalog:
    """`count` one-table collections c000.. with every third carrying the alias
    "second reading" and every fifth the label word "Zebra"."""
    db = DatabaseDecl(
        name="syn-db",
        description="synthetic",
        search_blurb="synthetic",
        license=("CC-BY-4.0", "https://creativecommons.org/licenses/by/4.0/"),
    )
    tables, collections = [], []
    for n in range(count):
        table = f"t{n:03d}"
        tables.append(
            TableDecl(
                database="syn-db",
                table=table,
                description=f"synthetic table {n}",
                source_type=SourceType.REFERENCE_MATERIAL,
                summary_origin=SummaryOrigin.UNKNOWN,
                attribution="Synthetic attribution",
                fields=("title",),
                light=("title",),
                record_search=RecordSearch(fields=("title",)),
            )
        )
        collections.append(
            CollectionDecl(
                id=f"c{n:03d}",
                label=f"Synthetic {'Zebra ' if n % 5 == 0 else ''}collection {n}",
                purpose="Synthetic collection for paging tests.",
                source_type=SourceType.REFERENCE_MATERIAL,
                database="syn-db",
                tables=(table,),
                default_search=n % 2 == 0,
                aliases=("second reading",) if n % 3 == 0 else (),
            )
        )
    return Catalog(
        revision=revision,
        databases=(db,),
        tables=tuple(tables),
        withheld=(),
        collections=tuple(collections),
    )


def install(monkeypatch, catalog: Catalog) -> None:
    monkeypatch.setattr(config, "CATALOG", catalog)


def bump_revision(monkeypatch, revision: str) -> None:
    monkeypatch.setattr(config, "CATALOG", dataclasses.replace(config.CATALOG, revision=revision))
