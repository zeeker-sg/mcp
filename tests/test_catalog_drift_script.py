"""scripts/catalog_drift.py: read-only, anonymous, counts-only by default
(names only behind a local flag), exit status reflects drift. Offline: the
upstream is an httpx.MockTransport serving the reviewed snapshot."""

from __future__ import annotations

import json

import httpx
import pytest
from scripts.catalog_drift import main

from tests.test_catalog import SNAPSHOT, _snapshot_payload


def _transport(mutate=None, seen=None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        db = request.url.path.strip("/").removesuffix(".json")
        payload = _snapshot_payload(db)
        if mutate:
            mutate(db, payload)
        return httpx.Response(200, json=payload)

    return httpx.MockTransport(handler)


def test_no_drift_on_the_reviewed_snapshot(capsys) -> None:
    seen: list[httpx.Request] = []
    assert main([], transport=_transport(seen=seen)) == 0
    assert all(r.method == "GET" for r in seen)
    assert not any("authorization" in r.headers or "cookie" in r.headers for r in seen)
    assert "DRIFT" not in capsys.readouterr().out


_UNREVIEWED = "zz_mrk_unreviewed_q15"


def _add_unreviewed(db, payload):
    if db == "sglawwatch":
        payload["tables"].append({"name": _UNREVIEWED, "columns": [f"{_UNREVIEWED}_col"]})
        for t in payload["tables"]:
            if t["name"] == "headlines":
                t["columns"].append(f"{_UNREVIEWED}_c2")


def _no_ci(monkeypatch) -> None:
    for var in ("GITHUB_ACTIONS", "CI"):
        monkeypatch.delenv(var, raising=False)


def test_default_drift_output_is_counts_and_fingerprint_only(capsys, monkeypatch) -> None:
    """Review comment 15: the default output (what the public Actions log
    shows) carries no unreviewed name; the drift exit code stays 1."""
    _no_ci(monkeypatch)
    assert main([], transport=_transport(_add_unreviewed)) == 1
    captured = capsys.readouterr()
    assert "mrk_unreviewed" not in captured.out + captured.err
    assert "sglawwatch: DRIFT (fingerprint " in captured.out
    assert "undeclared table (closed until reviewed): 1" in captured.out
    assert "undeclared column (closed until reviewed): 1" in captured.out


def test_show_names_prints_names_locally(capsys, monkeypatch) -> None:
    _no_ci(monkeypatch)
    assert main(["--show-names"], transport=_transport(_add_unreviewed)) == 1
    out = capsys.readouterr().out
    assert "sglawwatch: DRIFT" in out
    assert _UNREVIEWED in out and f"headlines.{_UNREVIEWED}_c2" in out


@pytest.mark.parametrize("var", ["GITHUB_ACTIONS", "CI"])
def test_show_names_refuses_to_print_in_ci(var, capsys, monkeypatch) -> None:
    _no_ci(monkeypatch)
    monkeypatch.setenv(var, "true")
    assert main(["--show-names"], transport=_transport(_add_unreviewed)) == 1
    captured = capsys.readouterr()
    assert "mrk_unreviewed" not in captured.out + captured.err
    assert "sglawwatch: DRIFT (fingerprint " in captured.out
    assert "--show-names" in captured.err


def test_unreachable_upstream_exits_2() -> None:
    def handler(request):
        return httpx.Response(503)

    assert main([], transport=httpx.MockTransport(handler)) == 2


def test_capture_reproduces_the_snapshot(tmp_path) -> None:
    out = tmp_path / "snap.json"
    assert main(["--capture", str(out)], transport=_transport()) == 0
    assert json.loads(out.read_text())["databases"] == SNAPSHOT


def test_drift_workflow_is_opt_in_pinned_and_outside_normal_ci() -> None:
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows"
    wf = (root / "catalog-drift.yml").read_text()
    assert "workflow_dispatch:" in wf and "cron:" in wf
    assert "vars.CATALOG_DRIFT_ENABLED == 'true'" in wf
    assert "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1" in wf
    assert "astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951" in wf
    assert "pull_request" not in wf and "push:" not in wf
    # Names stay out of the public job log: the workflow never asks for them.
    steps = [ln for ln in wf.splitlines() if not ln.lstrip().startswith("#")]
    assert not any("--show-names" in ln for ln in steps)
    assert "catalog_drift" not in (root / "ci.yml").read_text()
