"""EVID-1 / SRCH-1 — RRF fusion identity (acceptance row 08).

Distinct evidence types sharing a URL stay separate in `bm25_rrf`; a passage
still fuses into its own parent record. The fusion key is a declared catalog
fact (`RecordSearch.fusion_group`, default: the table itself), and the env
switch `SEARCH_RRF_SEPARATE_SOURCES` restores the base fusion exactly.

`tests/fixtures/evidence/rrf_base_outputs.json` was captured from the base
branch before the change (see tests/core/evidence_fusion_scenarios.py).
"""

from __future__ import annotations

import copy
import json
import os
import pathlib
import subprocess
import sys

import pytest

from mcp_zeeker import config
from mcp_zeeker.core.search import _rrf_merge
from tests.core.evidence_fusion_scenarios import (
    MERGE_SCENARIOS,
    U_COOKIE_ONLY,
    U_JUDGMENT,
    U_OTHER_JUDGMENT,
)

BASE = json.loads(
    (
        pathlib.Path(__file__).parents[1] / "fixtures" / "evidence" / "rrf_base_outputs.json"
    ).read_text()
)["merge"]


def _merge(name: str, *, reverse: bool = False) -> list[list]:
    lists = MERGE_SCENARIOS[name]
    if reverse:
        lists = list(reversed(lists))
    rows_by = {k: copy.deepcopy(v) for k, v in lists}
    return [
        [r["url"], r["database"], r["table"], r["title"], r["_fused_score"]]
        for r in _rrf_merge(rows_by, 100)
    ]


@pytest.mark.parametrize("name", sorted(MERGE_SCENARIOS))
def test_switch_off_is_byte_identical_to_the_base(monkeypatch, name) -> None:
    monkeypatch.setattr(config, "SEARCH_RRF_SEPARATE_SOURCES", False)
    assert json.dumps(_merge(name)) == json.dumps(BASE[name])


def test_summary_issue_and_judgment_sharing_a_url_stay_separate() -> None:
    out = _merge("summary_issue_and_judgment_share_a_url")
    at = [(r[1], r[2]) for r in out if r[0] == U_JUDGMENT]
    assert sorted(at) == [
        ("sg-law-cookies", "cookies"),
        ("sg-law-cookies", "judgment_issues"),
        ("zeeker-judgements", "judgments"),
    ]
    # Each keeps its own single-list score; nothing borrowed from the others.
    scores = {(r[1], r[2]): r[4] for r in out if r[0] == U_JUDGMENT}
    assert scores[("sg-law-cookies", "cookies")] == pytest.approx(1 / 61)
    assert scores[("sg-law-cookies", "judgment_issues")] == pytest.approx(1 / 61)
    assert scores[("zeeker-judgements", "judgments")] == pytest.approx(1 / 62)
    assert len(out) == 5 and {r[0] for r in out} == {U_JUDGMENT, U_OTHER_JUDGMENT, U_COOKIE_ONLY}


def test_passage_still_fuses_into_its_own_parent_record() -> None:
    out = _merge("passage_fuses_into_its_parent")
    assert out == BASE["passage_fuses_into_its_parent"]  # unchanged by the switch
    assert len(out) == 2
    assert out[0][0] == U_JUDGMENT and out[0][4] == pytest.approx(1 / 62 + 1 / 61)


def test_commentary_and_the_judgment_it_links_to_are_two_rows() -> None:
    out = _merge("commentary_and_judgment_share_a_url")
    at = sorted((r[1], r[2]) for r in out if r[0] == U_OTHER_JUDGMENT)
    assert at == [("sglawwatch", "commentaries"), ("zeeker-judgements", "judgments")]


def test_exact_tie_lists_the_primary_record_first() -> None:
    out = _merge("exact_tie_derived_vs_primary")
    assert [(r[1], r[2]) for r in out] == [
        ("zeeker-judgements", "judgments"),
        ("sg-law-cookies", "cookies"),
    ]
    assert out[0][4] == out[1][4]


def test_guidance_within_list_rule_is_unchanged() -> None:
    assert _merge("guidance_within_list_duplicates") == BASE["guidance_within_list_duplicates"]


def test_null_urls_never_fuse_and_unknown_tables_are_their_own_group() -> None:
    out = _merge("null_urls")
    assert sum(1 for r in out if r[0] is None) == 2
    assert sorted((r[1], r[2]) for r in out if r[0] == "https://example.test/x") == [
        ("dbA", "t1"),
        ("dbB", "t2"),
    ]


@pytest.mark.parametrize("name", sorted(MERGE_SCENARIOS))
def test_order_is_deterministic(name) -> None:
    first = _merge(name)
    assert _merge(name) == first
    # List order only decides which row is kept on an exact rank tie inside
    # one group; the (url, database, table) sequence never depends on it.
    assert [r[:3] for r in _merge(name, reverse=True)] == [r[:3] for r in first]


def test_fusion_key_is_a_declared_catalog_fact() -> None:
    for key, group in config.SEARCH_RRF_FUSION_KEYS.items():
        db, table = key.split(".", 1)
        decl = config.CATALOG.table(db, table)
        assert decl is not None and (decl.record_search or decl.passage_search)
        rs = decl.record_search
        assert group == ((rs.fusion_group if rs else None) or key)
        assert group == config.CATALOG.fusion_key(db, table)
    # No reviewed cross-table group exists today: every table is its own.
    assert all(k == v for k, v in config.SEARCH_RRF_FUSION_KEYS.items())


def test_primary_tables_are_derived_from_declared_source_types() -> None:
    from mcp_zeeker.core.catalog import PRIMARY_SOURCE_TYPES

    for t in config.CATALOG.tables:
        assert (t.key in config.SEARCH_PRIMARY_SOURCE_TABLES) == (
            t.source_type in PRIMARY_SOURCE_TYPES
        )


@pytest.mark.parametrize(
    "raw,expected",
    [("", True), ("1", True), ("on", True), ("0", False), ("false", False), ("Off", False)],
)
def test_rollback_switch_env_values(raw, expected) -> None:
    env = {**os.environ, "SEARCH_RRF_SEPARATE_SOURCES": raw}
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "from mcp_zeeker import config; print(config.SEARCH_RRF_SEPARATE_SOURCES)",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert out == str(expected)
