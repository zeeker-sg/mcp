"""Third review: the search switches an operator sets in the production
deployment.

`docker-compose.yml` passes an explicit list of variables to the container, so
a switch that is not listed cannot be set from the host `.env`.

- `SEARCH_WITHHELD_TABLE_ORDER` (newsroom feeds by date) is passed through. An
  image that does not know it ignores it.
- `SEARCH_RANKING` (the way back to `legacy`) is NOT passed through yet, on
  purpose (found in verification). Compose passes a variable the host leaves
  unset as an EMPTY string, and the image pinned in the same file reads an
  empty value literally: neither `legacy` nor `bm25_rrf`, which turns fusion
  off with the owner token and selects the owner-only SQL path without it.
  The line may be added only together with a pin to an image whose config
  reads empty as unset; the guard test below enforces that.

In this code an empty, blank, mis-cased or unrecognised `SEARCH_RANKING` never
selects a ranking by accident: case is ignored and anything that is not one of
the three names reads as unset (ranked with the owner token, `legacy` without).
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "ZEEKER_FULL_ACCESS_TOKEN"
# The pass-through line itself, not a mention of it in a comment.
RANKING_LINE = re.compile(r"^\s+SEARCH_RANKING: \$\{SEARCH_RANKING:-\}\s*$", re.MULTILINE)
# How an image that predates this change reads the variable: "" is a value.
LITERAL_READ = 'os.getenv("SEARCH_RANKING", "bm25_rrf"'


def _compose() -> str:
    return (ROOT / "docker-compose.yml").read_text()


def test_compose_passes_the_newsroom_order_through() -> None:
    name = "SEARCH_WITHHELD_TABLE_ORDER"
    assert re.search(rf"^\s+{name}: \$\{{{name}:-\}}\s*$", _compose(), re.MULTILINE)


def test_compose_does_not_hand_an_empty_ranking_to_an_image_that_reads_it_literally() -> None:
    compose = _compose()
    if not RANKING_LINE.search(compose):
        return  # not passed through: the pinned image keeps its own default
    sha = re.search(r"image: ghcr\.io/zeeker-sg/mcp:([0-9a-f]{40})", compose).group(1)
    shown = subprocess.run(
        ["git", "show", f"{sha}:src/mcp_zeeker/config.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if shown.returncode != 0:
        pytest.skip("the pinned image's commit is not in this clone")
    assert LITERAL_READ not in shown.stdout, (
        f"docker-compose.yml passes an empty SEARCH_RANKING to image {sha[:8]}, "
        "whose config reads an empty value literally"
    )


def test_this_code_does_not_read_the_ranking_literally() -> None:
    """So the Compose line is safe once the pin points at this code."""
    assert LITERAL_READ not in (ROOT / "src/mcp_zeeker/config.py").read_text()


@pytest.mark.parametrize("name", ["SEARCH_RANKING", "SEARCH_WITHHELD_TABLE_ORDER"])
def test_env_example_documents_the_switch(name: str) -> None:
    example = (ROOT / ".env.example").read_text()
    assert re.search(rf"^# {name}=", example, re.MULTILINE)


def _config(expr: str, raw: str | None, *, token: bool) -> str:
    env = {k: v for k, v in os.environ.items() if k not in ("SEARCH_RANKING", TOKEN)}
    if raw is not None:
        env["SEARCH_RANKING"] = raw
    if token:
        env[TOKEN] = "test-token-not-a-secret"
    out = subprocess.run(
        [sys.executable, "-c", f"from mcp_zeeker import config; print({expr})"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def _ranking(raw: str | None, *, token: bool) -> str:
    return _config("config.SEARCH_RANKING", raw, token=token)


@pytest.mark.parametrize("raw", [None, "", "   "], ids=["unset", "empty", "blank"])
def test_empty_ranking_means_unset(raw: str | None) -> None:
    assert _ranking(raw, token=False) == "legacy"
    assert _ranking(raw, token=True) == "bm25_rrf"


@pytest.mark.parametrize(
    ("raw", "ranking"),
    [
        ("legacy", "legacy"),
        ("bm25", "bm25"),
        ("bm25_rrf", "bm25_rrf"),
        (" legacy ", "legacy"),
        ("LEGACY", "legacy"),
        ("Legacy", "legacy"),
        ("BM25", "bm25"),
        ("BM25_RRF", "bm25_rrf"),
        ("bm25_rrf ", "bm25_rrf"),
    ],
)
@pytest.mark.parametrize("token", [False, True])
def test_a_ranking_name_is_read_whatever_its_case(raw: str, ranking: str, token: bool) -> None:
    assert _ranking(raw, token=token) == ranking


@pytest.mark.parametrize("raw", ["legcay", "off", "0", "none", "rrf", "bm25-rrf"])
def test_an_unrecognised_ranking_reads_as_unset(raw: str) -> None:
    assert _ranking(raw, token=False) == "legacy"
    assert _ranking(raw, token=True) == "bm25_rrf"


@pytest.mark.parametrize("raw", ["", "LEGACY", "Legacy", "legcay", "off"])
def test_no_spelling_selects_the_sql_path_without_a_token(raw: str) -> None:
    """`passage_search_enabled()` is the owner-only SQL path."""
    assert _config("config.passage_search_enabled()", raw, token=False) == "False"
