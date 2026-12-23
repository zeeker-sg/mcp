"""Compare the live upstream schema with the publication catalog (PUB-1).

Operator tool, never imported by the server. Read-only and anonymous: one
GET of ``<upstream>/<db>.json`` per allowed database, no credentials, no
row data. Unlike the runtime ``catalog_drift`` log event (counts and a
fingerprint only), this prints table, column and index NAMES, because the
operator reviewing drift needs them.

Usage::

    uv run python scripts/catalog_drift.py                 # report; exit 1 on drift
    uv run python scripts/catalog_drift.py --upstream URL  # another Datasette
    uv run python scripts/catalog_drift.py --capture PATH  # write a names-only snapshot

``--capture`` writes the shape of tests/fixtures/catalog/schema_snapshot.json.
Replace that fixture only after a data-steward review: tests/test_catalog.py
requires every entry in it to be classified by the catalog.

Exit codes: 0 no drift, 1 drift found, 2 upstream unreachable or malformed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys

import httpx

from mcp_zeeker import config
from mcp_zeeker.core.catalog import compute_drift, normalize_snapshot
from mcp_zeeker.core.config_lookup import hidden_columns_for

_KINDS = (
    ("undeclared_tables", "undeclared table (closed until reviewed)"),
    ("undeclared_columns", "undeclared column (closed until reviewed)"),
    ("unconfined_indexes", "index holds unapproved columns (channel blocked)"),
    ("missing_tables", "declared table missing or hidden upstream"),
    ("missing_columns", "declared column missing upstream"),
    ("missing_indexes", "declared search index missing upstream (channel blocked)"),
)


def _fetch(client: httpx.Client, db: str) -> list:
    response = client.get(f"/{db}.json")
    response.raise_for_status()
    tables = response.json().get("tables")
    if not isinstance(tables, list):
        raise ValueError(f"{db}: response has no table list")
    return tables


def main(argv: list[str] | None = None, transport: httpx.BaseTransport | None = None) -> int:
    """`transport` is a test seam (httpx.MockTransport); production omits it."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--upstream", default="https://data.zeeker.sg")
    parser.add_argument("--capture", metavar="PATH", help="write a names-only snapshot")
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args(argv)

    headers = {"User-Agent": "zeeker-mcp-catalog-drift"}
    fetched: dict[str, list] = {}
    try:
        with httpx.Client(
            base_url=args.upstream.rstrip("/"),
            timeout=args.timeout,
            headers=headers,
            transport=transport,
        ) as client:
            for db in config.ALLOWED_DATABASES:
                fetched[db] = _fetch(client, db)
    except (httpx.HTTPError, ValueError) as exc:
        print(f"error: could not read upstream schema: {type(exc).__name__}", file=sys.stderr)
        return 2

    if args.capture:
        snapshot = {
            "_comment": (
                "Reviewed upstream schema snapshot (names only: tables, columns, FTS "
                "index columns). Regenerate only through scripts/catalog_drift.py "
                "--capture after a data-steward review; tests/test_catalog.py requires "
                "every entry to be classified by the catalog."
            ),
            "captured_on": dt.date.today().isoformat(),
            "databases": {db: {"tables": normalize_snapshot(t)} for db, t in fetched.items()},
        }
        with open(args.capture, "w", encoding="utf-8") as fh:
            json.dump(snapshot, fh, indent=2)
            fh.write("\n")
        print(f"wrote {args.capture}")

    print(f"catalog revision {config.CATALOG_REVISION}")
    drifted = False
    for db, tables in fetched.items():
        drift = compute_drift(config.CATALOG, db, tables, hidden_columns_for)
        if not drift:
            print(f"{db}: no drift")
            continue
        drifted = True
        print(f"{db}: DRIFT (fingerprint {drift.fingerprint()})")
        for attr, label in _KINDS:
            for name in getattr(drift, attr):
                print(f"  {label}: {name}")
    return 1 if drifted else 0


if __name__ == "__main__":
    sys.exit(main())
