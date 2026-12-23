"""
Per-row citation synthesis — D6-05 / D6-06 / D6-07 / D6-08.

`synthesize_citation(database, table, row, retrieved_at)` produces the
citation string that ships under `Envelope.data[i]["_citation"]` (Plan 06-02
wires the emission site). Behavior:

- Template lookup via `config.CITATION_TEMPLATES.get((database, table),
  config.DEFAULT_CITATION_TEMPLATE)` — tuple keys, no string-key split.
- `str.format_map(_SafeDict(row, retrieved_at))` does the substitution.
- `_SafeDict` is a `defaultdict(str)` subclass — missing keys render as `""`
  (NOT `KeyError`, NOT `"{name}"`).
- Pitfall 5: None-valued source row fields are rewritten to `""` in
  `_SafeDict.__init__` BEFORE substitution, so `{case_name}` never renders
  the string `"None"`.
- Synthetic `{retrieved_at}` placeholder is injected by `_SafeDict.__init__`
  bound to `retrieved_at.isoformat()` — last-write-wins so an upstream column
  literally named `retrieved_at` cannot shadow the synthetic placeholder.

Templates use ONLY simple `{name}` placeholders — no attribute access
(`{x.y}`) and no indexing (`{x[0]}`). The lint is enforced by
`tests/test_citation_synthesis.py` (filled GREEN in Plan 06-03); the
foundation here keeps the contract trivial to audit.
"""

from __future__ import annotations

import ipaddress
import re
import string
import unicodedata
from collections import defaultdict
from datetime import datetime
from urllib.parse import urlsplit

from mcp_zeeker import config


class _SafeDict(defaultdict):
    """defaultdict(str) wrapper that pre-processes None values and injects
    the synthetic `{retrieved_at}` placeholder.

    Pitfall 5: a citation template renders `{x}` as the str representation
    of `x`. For Python's default `None`, that would be the literal string
    `"None"`, which is wrong for a citation. `__init__` rewrites every
    None-valued entry from `src` to `""` BEFORE storage so subsequent
    `__getitem__` returns `""`.

    Missing-key lookups return `""` via the `defaultdict(str)` factory; no
    KeyError, no template-stub leakage.
    """

    def __init__(self, src: dict, retrieved_at: datetime) -> None:
        super().__init__(str)
        for k, v in src.items():
            self[k] = "" if v is None else v
        # D6-07: synthetic retrieved_at placeholder; last-write-wins so an
        # upstream column literally named `retrieved_at` cannot shadow it.
        self["retrieved_at"] = retrieved_at.isoformat()


def synthesize_citation(database: str, table: str, row: dict, retrieved_at: datetime) -> str:
    """Render the per-row citation string.

    D6-05 / D6-06 / D6-07 / D6-08: template lookup is keyed on the
    `(database, table)` tuple; missing-key entries fall through to
    `config.DEFAULT_CITATION_TEMPLATE` (which uses `{url}` — fragments tables
    intentionally fall through here because they have no `url` column, and
    the LLM has the parent URL from the filter that drove the fragment-join
    query, so per-fragment citation is not load-bearing).
    """
    template = config.CITATION_TEMPLATES.get((database, table), config.DEFAULT_CITATION_TEMPLATE)
    if (database, table) == ("zeeker-judgements", "citation_principles") and not str(
        row.get("paragraph_number") or ""
    ).strip():
        template = template.replace(" at [{paragraph_number}]", "")
    for field, segment in config.CITATION_OPTIONAL_SEGMENTS.get((database, table), {}).items():
        if _is_blank(row.get(field)):
            template = template.replace(segment, "")
    return template.format_map(_SafeDict(row, retrieved_at))


def _is_blank(value: object) -> bool:
    return value is None or not str(value).strip()


def citation_locator_column(database: str, table: str) -> str | None:
    """The column a row of `database.table` must carry to be citable, or None.

    EVID-1: sole reader of `config.CITATION_LOCATOR_COLUMNS`. Tables without a
    declaration keep their existing behaviour.
    """
    return config.CITATION_LOCATOR_COLUMNS.get((database, table))


# Scheme and authority of an absolute http(s) URL, anchored at the first
# character: the authority runs to the first "/", "?" or "#".
_HTTP_AUTHORITY = re.compile(r"https?://([^/?#]*)", re.IGNORECASE)


def locator_url_usable(value: object) -> bool:
    """True when `value` is a source locator a reader can follow (EVID-1).

    The rule, and nothing stricter: a `str` that starts with `http://` or
    `https://` (any case) and has a well-formed authority: a non-empty host,
    no whitespace, and a numeric port in 1–65535 when a `:` follows the host
    (R18 — `:99999`, `:abc`, an empty `:` and `:0` are unusable). Path, query
    and fragment are not inspected — real publisher
    links carry spaces there and must stay citable. The value is never
    normalised, stripped or re-encoded; callers emit it as stored.

    Because it is emitted as stored into a citation and a `lookup`, it must
    be one printable line: a control character, a line or paragraph break, an
    invisible format character (zero-width, bidirectional override) or any
    whitespace other than a plain space makes the whole value unusable,
    wherever it sits. Plain spaces and non-ASCII letters stay usable.

    A blank value, a placeholder such as "unavailable", a relative link, a
    scheme-less host and any non-string are all unusable.
    """
    if not isinstance(value, str):
        return False
    if any(_unsafe_in_locator(ch) for ch in value):
        return False
    match = _HTTP_AUTHORITY.match(value)
    if match is None:
        return False
    authority = match.group(1)
    if not authority or any(ch.isspace() for ch in authority):
        return False
    if not _authority_well_formed(authority):
        return False
    try:
        return bool(urlsplit(value).hostname)
    except ValueError:
        return False


def _unsafe_in_locator(ch: str) -> bool:
    """A character that may not appear anywhere in a locator: control (Cc),
    format (Cf), line or paragraph separator (Zl, Zp), or whitespace other
    than U+0020."""
    if ch == " ":
        return False
    return ch.isspace() or unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"}


def _authority_well_formed(authority: str) -> bool:
    """R18: `[userinfo@]host[:port]` with a well-formed host and, when a `:`
    follows the host, a numeric port in 1–65535 (no empty port, no `:0`).

    The host is a bracketed IPv6 literal or dot-separated labels of letters,
    digits, `-` and `_` (one trailing dot allowed). Userinfo is tolerated as
    stored (a reader can still follow the link). Pure check, never a rewrite.
    """
    if "\\" in authority:
        return False
    hostport = authority.rpartition("@")[2]
    if hostport.startswith("["):
        end = hostport.find("]")
        if end == -1:
            return False
        try:
            ipaddress.IPv6Address(hostport[1:end])
        except ValueError:
            return False
        rest = hostport[end + 1 :]
        if rest == "":
            return True
        if not rest.startswith(":"):
            return False
        return _port_valid(rest[1:])
    host, sep, port = hostport.partition(":")
    if sep and not _port_valid(port):
        return False
    return _reg_name_valid(host)


def _port_valid(port: str) -> bool:
    return port.isascii() and port.isdigit() and 1 <= int(port) <= 65535


def _reg_name_valid(host: str) -> bool:
    if host.endswith("."):
        host = host[:-1]
    if not host:
        return False
    return all(
        label and all(ch.isalnum() or ch in "-_" for ch in label) for label in host.split(".")
    )


def citation_locator_missing(database: str, table: str, row: dict) -> bool:
    """True when `row` lacks a usable declared source locator — blank, NULL, a
    placeholder, a relative link or a non-string (`locator_url_usable`) — so
    no safe citation can be built for it. Callers fail the retrieval call or
    the search target explicitly instead of emitting the row. Every declared
    locator is a URL column."""
    locator = citation_locator_column(database, table)
    return locator is not None and not locator_url_usable(row.get(locator))


def citation_input_columns(database: str, table: str) -> set[str]:
    """Upstream columns a `_citation` for `database.table` needs: the
    template's placeholders plus the declared locator column. Callers fetch
    these internally and strip any the caller did not request."""
    if (database, table) in config.FRAGMENT_PINPOINTS:
        # EVID-1: a fragment row is cited as its parent's locator plus its
        # pinpoint; the parent locator comes from the join, not the row.
        pinpoint = config.FRAGMENT_PINPOINTS[(database, table)]
        return {pinpoint} if pinpoint else set()
    template = config.CITATION_TEMPLATES.get((database, table), config.DEFAULT_CITATION_TEMPLATE)
    columns = placeholder_columns(template)
    locator = citation_locator_column(database, table)
    if locator is not None:
        columns.add(locator)
    return columns


def placeholder_columns(template: str) -> set[str]:
    """Extract upstream column names referenced as `{name}` placeholders in `template`.

    The synthetic `{retrieved_at}` placeholder (injected by `_SafeDict.__init__`
    in this module) is filtered out — callers won't try to fetch it from
    upstream Datasette.

    D6.1-02 / Finding #2: consumed by the transparent citation-column
    augmentation step in `query_table` / `fetch` / `search` row reshape.
    When the caller's `columns=` argument excludes a template-referenced
    column, those columns are silently added to the upstream `_col=`
    projection so `synthesize_citation` has values to substitute; the
    augmented columns are then stripped from the per-row response shape
    before envelope emission (so the agent never sees columns it didn't
    request).

    Implementation: `string.Formatter().parse(template)` yields
    `(literal_text, field_name, format_spec, conversion)` tuples; literal
    segments produce `field_name is None` which we filter out.

    Returns an empty set for templates with no placeholders.
    """
    names = {fn for _, fn, _, _ in string.Formatter().parse(template) if fn}
    names.discard("retrieved_at")
    return names


def fragment_pinpoint_column(database: str, table: str) -> str | None:
    """The pinpoint column of fragment table `database.table` (EVID-1), or
    None (not a fragment table, or no citable pinpoint). Sole reader of
    `config.FRAGMENT_PINPOINTS`."""
    return config.FRAGMENT_PINPOINTS.get((database, table))


def is_fragment_route(database: str, table: str) -> bool:
    """True for a public fragment table: its rows are cited through the parent."""
    return (database, table) in config.FRAGMENT_PINPOINTS


def fragment_citation(parent_locator: str, pinpoint: object) -> str:
    """EVID-1: a passage cites its parent's source locator plus the pinpoint
    (`"<parent locator> at [<pinpoint>]"`); a blank pinpoint is omitted.
    Callers guarantee a non-blank parent locator — a fragment whose parent is
    unknown is never emitted."""
    if _is_blank(pinpoint):
        return parent_locator
    return f"{parent_locator} at [{pinpoint}]"
