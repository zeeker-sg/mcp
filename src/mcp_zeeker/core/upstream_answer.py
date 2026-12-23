"""Shape check for a Datasette table-rows answer (SRCH-2 / EVID-1).

An HTTP 200 is not necessarily an answer. A body that is an upstream error
payload (`"ok": false`, or a non-empty `error`), or whose `rows` is missing,
null or not a list of objects, is an upstream failure — never an empty
result. Only `{"rows": [...objects...]}` is an answer; `{"rows": []}` is a
genuine empty one. The upstream `error` text is never read beyond its
truthiness (INJ-05).

An answer can also contradict itself (third review). `answer_shows_more` reads
the fields with which a table-rows answer says "more rows match than the ones
in `rows`": the continuation token (and its URL form), the truncation flag and
the row count. A lookup that sent no continuation token must not conclude "nothing
matches" or "exactly this one matches" from an answer that says otherwise.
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


def answer_shows_more(result: dict, read: int) -> bool:
    """True when a table-rows answer itself says more rows match than the
    `read` rows taken from it.

    These fields can say so: a continuation token (`next`, or `next_url`,
    neither null nor empty), the truncation flag (`truncated` anything but
    null or false), and a `filtered_table_rows_count` above `read`. A count that is present but is
    not a non-negative integer is not a count: the answer cannot be trusted to
    be complete, so it reads as "more".

    A null or absent count says nothing: Datasette sends null when its own
    count query runs out of time, on an otherwise complete answer. A count
    below `read` is no evidence of further rows either.

    Only for a request that sent no continuation token: on a continuation page
    the count is the whole filtered set, so zero rows with a positive count is
    an ordinary last page. Only presence, type and size are read; no value is
    returned or logged (INJ-05).
    """
    for key in ("next", "next_url"):
        token = result.get(key)
        if token is not None and token != "":
            return True
    truncated = result.get("truncated")
    if truncated is not None and truncated is not False:
        return True
    count = result.get("filtered_table_rows_count")
    if count is None:
        return False
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return True
    return count > read
