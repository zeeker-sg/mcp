"""Shape check for a Datasette table-rows answer (SRCH-2 / EVID-1).

An HTTP 200 is not necessarily an answer. A body that is an upstream error
payload (`"ok": false`, or a non-empty `error`), or whose `rows` is missing,
null or not a list of objects, is an upstream failure — never an empty
result. Only `{"rows": [...objects...]}` is an answer; `{"rows": []}` is a
genuine empty one. The upstream `error` text is never read beyond its
truthiness (INJ-05).
"""

from __future__ import annotations


def answer_rows(result: object) -> list[dict] | None:
    """The rows of a table-rows answer, or None when `result` is not one."""
    if not isinstance(result, dict):
        return None
    if result.get("ok") is False or result.get("error"):
        return None
    rows = result.get("rows")
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return None
    return rows
