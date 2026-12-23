"""Helpers for the frozen legacy contract (tests/fixtures/contract/legacy_3171d2f).

Capture side (used once by scripts/perf/capture_contract_baseline.py at commit
3171d2f) and compare side (used by the contract tests). See
tests/fixtures/contract/README.md for the rules.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

from fastmcp import Client

from tests.perf.harness import (
    CONTRACT_DIR,
    ERROR_SCENARIOS,
    SCENARIOS,
    legacy_env,
    measure,
    run_calls,
)

CORRECTIONS_FILE = CONTRACT_DIR.parent / "expected_corrections.json"

# pydantic appends a version-specific docs URL to validation errors; strip it so the
# golden does not break on an unrelated pydantic bump.
_PYDANTIC_URL = re.compile(r"\n\s+For further information visit https://errors\.pydantic\.dev/\S+")


def normalise_text(text: str | None) -> str | None:
    return None if text is None else _PYDANTIC_URL.sub("", text)


def normalise_record(rec: dict) -> dict:
    rec = dict(rec)
    rec["text_blocks"] = [normalise_text(t) for t in rec["text_blocks"]]
    return rec


# -- tool / prompt definitions -------------------------------------------------


async def capture_tools(client: Client) -> list[dict]:
    tools = await client.list_tools()
    out = []
    for t in sorted(tools, key=lambda t: t.name):
        d = t.model_dump(mode="json", by_alias=True)
        out.append(
            {
                k: d.get(k)
                for k in ("name", "description", "inputSchema", "outputSchema", "annotations")
            }
        )
    return out


async def capture_prompts(client: Client) -> list[dict]:
    prompts = await client.list_prompts()
    out = []
    for p in sorted(prompts, key=lambda p: p.name):
        d = p.model_dump(mode="json", by_alias=True)
        out.append(
            {
                "name": d["name"],
                "description": d.get("description"),
                "arguments": [
                    {k: a.get(k) for k in ("name", "description", "required")}
                    for a in (d.get("arguments") or [])
                ],
            }
        )
    return out


# -- wire payloads -------------------------------------------------------------


async def capture_payloads(monkeypatch) -> dict[str, Any]:
    """Return {relative golden path: JSON-able object} for payloads, errors and dispatch counts."""
    from tests.perf.harness import freeze_retrieved_at

    freeze_retrieved_at(monkeypatch)
    files: dict[str, Any] = {}
    dispatch: dict[str, Any] = {}
    for sc in SCENARIOS:
        async with legacy_env(failures=sc.failures) as env:
            cold_recs, cold = await measure(env, sc.calls)
            _, warm = await measure(env, sc.calls)
        files[f"payloads/{sc.name}.json"] = [normalise_record(r) for r in cold_recs]
        dispatch[sc.name] = {
            "cold": {"requests": cold.requests, "paths": sorted(cold.paths)},
            "warm": {"requests": warm.requests, "paths": sorted(warm.paths)},
        }
    for code, label, sc in ERROR_SCENARIOS:
        async with legacy_env(failures=sc.failures) as env:
            recs = await run_calls(env.client, sc.calls)
        files[f"errors/{label}.json"] = {
            "catalog_code": code,
            "calls": [normalise_record(r) for r in recs],
        }
    files["errors/rate_limited.json"] = await capture_rate_limited()
    files["dispatch_counts.json"] = dispatch
    return files


async def capture_rate_limited() -> dict:
    """The one code that is HTTP-level: ASGI 429 from the rate-limit middleware."""
    import httpx

    from mcp_zeeker.core.middleware.rate_limit import RateLimitMiddleware

    async def ok_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    clock = [0.0]
    mw = RateLimitMiddleware(
        ok_app,
        burst=1,
        sustained_per_second=1.0,
        daily_limit=5000,
        store_cap=100,
        idle_ttl_seconds=3600,
        time_provider=lambda: clock[0],
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mw, client=("203.0.113.9", 4242)),
        base_url="http://testserver",
    ) as c:
        first = await c.post("/mcp/", json={})
        second = await c.post("/mcp/", json={})
    return {
        "catalog_code": "rate_limited",
        "first_status": first.status_code,
        "status": second.status_code,
        "retry_after_header": second.headers.get("retry-after"),
        "content_type": second.headers.get("content-type"),
        "body": second.json(),
    }


# -- corrections ---------------------------------------------------------------


def _parse_pointer(ptr: str) -> list[str]:
    if ptr == "":
        return []
    assert ptr.startswith("/"), f"bad JSON pointer {ptr!r}"
    return [p.replace("~1", "/").replace("~0", "~") for p in ptr[1:].split("/")]


def apply_pointer_op(doc: Any, op: dict) -> Any:
    """Apply one correction ({pointer, op: replace|remove|add, value}) to a copy of ``doc``."""
    doc = copy.deepcopy(doc)
    *parents, last = _parse_pointer(op["pointer"])
    cur = doc
    for part in parents:
        cur = cur[int(part)] if isinstance(cur, list) else cur[part]
    key: Any = int(last) if isinstance(cur, list) else last
    kind = op["op"]
    if kind == "remove":
        del cur[key]
    elif kind == "replace":
        assert key in cur if isinstance(cur, dict) else key < len(cur), "replace target missing"
        cur[key] = op["value"]
    elif kind == "add":
        if isinstance(cur, list):
            cur.insert(key, op["value"])
        else:
            cur[key] = op["value"]
    else:
        raise AssertionError(f"unknown correction op {kind!r}")
    return doc


def load_corrections() -> list[dict]:
    if not CORRECTIONS_FILE.exists():
        return []
    return json.loads(CORRECTIONS_FILE.read_text())["corrections"]


def expected_golden(rel: str) -> Any:
    """Golden document at ``rel`` with every documented correction for that file applied."""
    doc = json.loads((CONTRACT_DIR / rel).read_text())
    for corr in load_corrections():
        if corr["file"] == rel:
            doc = apply_pointer_op(doc, corr)
    return doc


def golden_is_corrected(rel: str) -> bool:
    return any(c["file"] == rel for c in load_corrections())
