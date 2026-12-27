"""Fixture set for the EVID-1 / SRCH-1 fusion change (acceptance row 08).

Shared by tests/core/test_rrf_evidence_identity.py (pure `_rrf_merge`) and
tests/tools/test_search_evidence.py (the real `search` tool in `bm25_rrf`).

`tests/fixtures/evidence/rrf_base_outputs.json` holds what the merge and the
tool returned for these inputs on the base branch (feat/next-10-deadline,
8d54099), BEFORE the fusion identity changed. With the rollback switch
(`config.SEARCH_RRF_SEPARATE_SOURCES = False`) the outputs must stay
byte-identical to it. Never regenerate that file from changed code.

Every URL is synthetic (`https://example.test/...`).
"""

from __future__ import annotations

from tests.perf.catalog_upstream import SNAPSHOT

U_JUDGMENT = "https://example.test/gd/s/2026_SGHC_1"  # judgment, cookie and issue share it
U_OTHER_JUDGMENT = "https://example.test/gd/s/2026_SGHC_2"  # judgment + commentary share it
U_COOKIE_ONLY = "https://example.test/cookie/only"
U_HEADLINE = "https://example.test/headline/1"


def _r(db: str, table: str, url: str | None, title: str) -> dict:
    """A normalized-row stand-in: only the keys `_rrf_merge` reads."""
    return {"title": title, "url": url, "database": db, "table": table}


# name -> ordered list of (list key, rows). A list key is (db, table) for a
# record list and (db, "<fragment>→<parent>") for a passage list, as
# `core.search._list_key` builds them.
MERGE_SCENARIOS: dict[str, list[tuple[tuple[str, str], list[dict]]]] = {
    # A derived summary (cookie), an extracted issue and the judgment all
    # carry the judgment's URL. Only the judgment is a court decision.
    "summary_issue_and_judgment_share_a_url": [
        (
            ("sg-law-cookies", "cookies"),
            [
                _r("sg-law-cookies", "cookies", U_JUDGMENT, "cookie on SGHC 1"),
                _r("sg-law-cookies", "cookies", U_COOKIE_ONLY, "cookie only"),
            ],
        ),
        (
            ("sg-law-cookies", "judgment_issues"),
            [_r("sg-law-cookies", "judgment_issues", U_JUDGMENT, "issue 1 of SGHC 1")],
        ),
        (
            ("zeeker-judgements", "judgments"),
            [
                _r("zeeker-judgements", "judgments", U_OTHER_JUDGMENT, "SGHC 2"),
                _r("zeeker-judgements", "judgments", U_JUDGMENT, "SGHC 1"),
            ],
        ),
    ],
    # A passage hit fuses into ITS OWN parent record (same table, same URL).
    "passage_fuses_into_its_parent": [
        (
            ("zeeker-judgements", "judgments"),
            [
                _r("zeeker-judgements", "judgments", U_OTHER_JUDGMENT, "SGHC 2"),
                _r("zeeker-judgements", "judgments", U_JUDGMENT, "SGHC 1"),
            ],
        ),
        (
            ("zeeker-judgements", "judgments_fragments→judgments"),
            [_r("zeeker-judgements", "judgments", U_JUDGMENT, "SGHC 1 (passage)")],
        ),
    ],
    # Commentary about a judgment links to the judgment.
    "commentary_and_judgment_share_a_url": [
        (
            ("sglawwatch", "commentaries"),
            [_r("sglawwatch", "commentaries", U_OTHER_JUDGMENT, "note on SGHC 2")],
        ),
        (
            ("sglawwatch", "headlines"),
            [_r("sglawwatch", "headlines", U_HEADLINE, "headline")],
        ),
        (
            ("zeeker-judgements", "judgments"),
            [_r("zeeker-judgements", "judgments", U_OTHER_JUDGMENT, "SGHC 2")],
        ),
    ],
    # Exact score tie between a derived row and the judgment at one URL.
    "exact_tie_derived_vs_primary": [
        (
            ("sg-law-cookies", "cookies"),
            [_r("sg-law-cookies", "cookies", U_JUDGMENT, "cookie on SGHC 1")],
        ),
        (
            ("zeeker-judgements", "judgments"),
            [_r("zeeker-judgements", "judgments", U_JUDGMENT, "SGHC 1")],
        ),
    ],
    # Guidance rows sharing a page URL inside one list stay distinct (row 06,
    # already delivered); across lists nothing else shares it.
    "guidance_within_list_duplicates": [
        (
            ("pdpc", "guidance_by_topic"),
            [
                _r("pdpc", "guidance_by_topic", "https://example.test/pdpc/g1", "g1 a"),
                _r("pdpc", "guidance_by_topic", "https://example.test/pdpc/g1", "g1 b"),
            ],
        ),
        (
            ("pdpc", "enforcement_decisions"),
            [_r("pdpc", "enforcement_decisions", "https://example.test/pdpc/e1", "e1")],
        ),
    ],
    # Rows without a URL never fuse with anything (unchanged).
    "null_urls": [
        (
            ("dbA", "t1"),
            [_r("dbA", "t1", None, "a"), _r("dbA", "t1", "https://example.test/x", "x")],
        ),
        (
            ("dbB", "t2"),
            [_r("dbB", "t2", None, "b"), _r("dbB", "t2", "https://example.test/x", "x2")],
        ),
    ],
}


# ---------------------------------------------------------------------------
# Wire scenario: the real search tool in bm25_rrf over the catalog upstream
# ---------------------------------------------------------------------------


def snapshot_row(db: str, table: str, i: int, **overrides: object) -> dict:
    """A full synthetic upstream row of `db.table` (every snapshot column),
    with `overrides` applied — e.g. a shared URL."""
    row: dict = {}
    for c in SNAPSHOT[db]["tables"][table]["columns"]:
        if c.endswith("url") or c in ("link", "source_link"):
            row[c] = f"https://example.test/{db}/{table}/{i}"
        elif "date" in c:
            row[c] = f"2026-01-{i + 1:02d}"
        else:
            row[c] = f"{table} {c} {i}"
    row.update(overrides)
    return row


# (db, table, channel) -> rows; every other default-scope target answers 0 hits.
WIRE_ROWS: dict[tuple[str, str, str], list[dict]] = {
    ("zeeker-judgements", "judgments", "record"): [
        snapshot_row("zeeker-judgements", "judgments", 0, source_url=U_OTHER_JUDGMENT),
        snapshot_row("zeeker-judgements", "judgments", 1, source_url=U_JUDGMENT),
    ],
    ("zeeker-judgements", "judgments", "passage"): [
        snapshot_row("zeeker-judgements", "judgments", 1, source_url=U_JUDGMENT),
    ],
    ("sg-law-cookies", "cookies", "record"): [
        snapshot_row("sg-law-cookies", "cookies", 0, source_url=U_JUDGMENT),
        snapshot_row("sg-law-cookies", "cookies", 1, source_url=U_COOKIE_ONLY),
    ],
    ("sg-law-cookies", "judgment_issues", "record"): [
        snapshot_row("sg-law-cookies", "judgment_issues", 0, source_url=U_JUDGMENT),
    ],
    ("sglawwatch", "commentaries", "record"): [
        snapshot_row("sglawwatch", "commentaries", 0, link=U_OTHER_JUDGMENT),
    ],
    ("sglawwatch", "headlines", "record"): [
        snapshot_row("sglawwatch", "headlines", 0, source_link=U_HEADLINE),
    ],
}
