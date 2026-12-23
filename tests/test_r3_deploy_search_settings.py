"""Third review: the two search switches an operator must be able to set in
the production deployment.

`docker-compose.yml` passes an explicit list of variables to the container, so
a switch that is not listed cannot be set from the host `.env`. Two were
missing: `SEARCH_RANKING` (the way back to `legacy`) and
`SEARCH_WITHHELD_TABLE_ORDER` (newsroom feeds by date).

Compose passes a variable the host leaves unset as an EMPTY string. An empty
`SEARCH_RANKING` must therefore mean "unset" (ranked with the owner token,
`legacy` without it): read literally it is "not legacy", which would send an
anonymous deployment down the owner-only SQL path.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SWITCHES = ("SEARCH_RANKING", "SEARCH_WITHHELD_TABLE_ORDER")
TOKEN = "ZEEKER_FULL_ACCESS_TOKEN"


@pytest.mark.parametrize("name", SWITCHES)
def test_compose_passes_the_switch_through(name: str) -> None:
    compose = (ROOT / "docker-compose.yml").read_text()
    assert re.search(rf"^\s+{name}: \$\{{{name}:-\}}\s*$", compose, re.MULTILINE)


@pytest.mark.parametrize("name", SWITCHES)
def test_env_example_documents_the_switch(name: str) -> None:
    example = (ROOT / ".env.example").read_text()
    assert re.search(rf"^# {name}=", example, re.MULTILINE)


def _ranking(raw: str | None, *, token: bool) -> str:
    env = {k: v for k, v in os.environ.items() if k not in ("SEARCH_RANKING", TOKEN)}
    if raw is not None:
        env["SEARCH_RANKING"] = raw
    if token:
        env[TOKEN] = "test-token-not-a-secret"
    out = subprocess.run(
        [sys.executable, "-c", "from mcp_zeeker import config; print(repr(config.SEARCH_RANKING))"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


@pytest.mark.parametrize("raw", [None, "", "   "], ids=["unset", "empty", "blank"])
def test_empty_ranking_means_unset(raw: str | None) -> None:
    assert _ranking(raw, token=False) == "'legacy'"
    assert _ranking(raw, token=True) == "'bm25_rrf'"


@pytest.mark.parametrize("raw", ["legacy", "bm25", "bm25_rrf", " legacy "])
@pytest.mark.parametrize("token", [False, True])
def test_an_explicit_ranking_is_kept(raw: str, token: bool) -> None:
    assert _ranking(raw, token=token) == repr(raw.strip())
