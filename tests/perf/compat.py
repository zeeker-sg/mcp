"""Backward-compatibility checker for JSON Schemas (legacy -> current).

Not an equality check: a later PR may *add* optional properties or loosen a
constraint, but must not remove a legacy property, change its type/default,
narrow its bounds, or make anything required that was optional.

Invariant (R17): any change that could make a previously valid instance
invalid is flagged, at every nesting level and through every keyword the
served schemas use — `properties`, schema-valued `additionalProperties`,
`patternProperties`, `items` / `prefixItems`, `anyOf` / `oneOf` / `allOf`,
`$ref`. A keyword this checker does not compare is never ignored: if it
appears or changes in the current schema it is reported (fail closed).

Direction matters. For *input* schemas nothing may become newly required. For
*output* schemas the mirror rule holds as well: every field that was required
must stay required, at every nesting level (a strict client may rely on it being
present), while adding optional properties is fine; and a frozen legacy response
must still validate, so nothing may become newly required there either.
"""

from __future__ import annotations

from typing import Any

# Keywords that never affect validity.
_ANNOTATION_KEYS = {
    "title",
    "description",
    "examples",
    "$defs",
    "definitions",
    "$comment",
    "$schema",
    "$id",
    "deprecated",
    "readOnly",
    "writeOnly",
}
# Compared by equality: any change is reported, in either direction.
_TYPE_KEYS = ("type", "format", "const", "$ref", "pattern", "multipleOf")
_LOWER_BOUNDS = ("minimum", "minLength", "minItems", "minProperties", "exclusiveMinimum")
_UPPER_BOUNDS = ("maximum", "maxLength", "maxItems", "maxProperties", "exclusiveMaximum")
# Every keyword `check_compatible` compares. Anything else is reported when it
# appears or changes (see `_uncompared`).
COMPARED_KEYS = frozenset(
    {
        *_TYPE_KEYS,
        *_LOWER_BOUNDS,
        *_UPPER_BOUNDS,
        "default",
        "enum",
        "uniqueItems",
        "properties",
        "required",
        "additionalProperties",
        "patternProperties",
        "items",
        "prefixItems",
        "anyOf",
        "oneOf",
        "allOf",
    }
)


def _deref(node: Any, root: dict) -> Any:
    seen = 0
    while isinstance(node, dict) and "$ref" in node and seen < 20:
        ref = node["$ref"]
        assert ref.startswith("#/"), f"non-local $ref {ref}"
        target: Any = root
        for part in ref[2:].split("/"):
            target = target[part]
        siblings = {k: v for k, v in node.items() if k != "$ref"}
        # A keyword beside `$ref` applies TOGETHER with the target (2020-12):
        # where both set it differently, keep the sibling as an extra allOf
        # branch instead of letting the target overwrite it (fail closed).
        clash = {
            k: v
            for k, v in siblings.items()
            if k in target and target[k] != v and k not in _ANNOTATION_KEYS
        }
        node = {**siblings, **target}
        if clash:
            node["allOf"] = [*node.get("allOf", []), clash]
        seen += 1
    return node


def _extra(node: dict) -> Any:
    """`additionalProperties` normalised: True (absent / true / {}) accepts any
    extra key, False rejects every one, a dict is a value schema."""
    value = node.get("additionalProperties", True)
    return True if value == {} else value


def _uncompared(old: dict, new: dict, path: str) -> list[str]:
    errs = []
    for key in sorted(set(new) - COMPARED_KEYS - _ANNOTATION_KEYS):
        if old.get(key, "<none>") != new[key]:
            errs.append(f"{path}: keyword {key!r} is not compared by this checker")
    return errs


def check_compatible(
    old: Any, new: Any, old_root: dict, new_root: dict, path: str, *, output: bool
) -> list[str]:
    """Return a list of human-readable incompatibilities (empty == compatible)."""
    old, new = _deref(old, old_root), _deref(new, new_root)
    if not isinstance(old, dict):
        return [] if old == new else [f"{path}: {old!r} -> {new!r}"]
    if not isinstance(new, dict):
        return [f"{path}: schema became {new!r}"]

    def sub(o: Any, n: Any, p: str) -> list[str]:
        return check_compatible(o, n, old_root, new_root, p, output=output)

    errs: list[str] = _uncompared(old, new, path)
    for key in _TYPE_KEYS:
        if old.get(key) != new.get(key):
            errs.append(f"{path}: {key} {old.get(key)!r} -> {new.get(key)!r}")
    if old.get("default", "<none>") != new.get("default", "<none>"):
        errs.append(
            f"{path}: default {old.get('default', '<none>')!r} -> {new.get('default', '<none>')!r}"
        )
    if "enum" in new and (
        "enum" not in old or not set(map(repr, old["enum"])) <= set(map(repr, new["enum"]))
    ):
        errs.append(f"{path}: enum lost values")
    elif "enum" in old and "enum" not in new and output:
        errs.append(f"{path}: enum dropped")
    for key in _LOWER_BOUNDS:
        if key in new and new[key] > old.get(key, float("-inf")):
            errs.append(f"{path}: {key} narrowed {old.get(key)!r} -> {new[key]!r}")
    for key in _UPPER_BOUNDS:
        if key in new and new[key] < old.get(key, float("inf")):
            errs.append(f"{path}: {key} narrowed {old.get(key)!r} -> {new[key]!r}")
    if new.get("uniqueItems") and not old.get("uniqueItems"):
        errs.append(f"{path}: uniqueItems narrowed")

    # -- object keywords ---------------------------------------------------
    old_extra, new_extra = _extra(old), _extra(new)
    if isinstance(old_extra, dict) and isinstance(new_extra, dict):
        errs += sub(old_extra, new_extra, f"{path}{{*}}")
    elif old_extra is False:
        if new_extra is not False:
            errs.append(f"{path}: additionalProperties changed from False")
    elif new_extra is False or (old_extra is True and isinstance(new_extra, dict)):
        errs.append(f"{path}: additionalProperties narrowed {old_extra!r} -> {new_extra!r}")
    elif output and isinstance(old_extra, dict) and new_extra is True:
        errs.append(f"{path}: additionalProperties value schema dropped")
    old_pat, new_pat = old.get("patternProperties", {}), new.get("patternProperties", {})
    for pattern, schema in old_pat.items():
        if pattern not in new_pat:
            errs.append(f"{path}: patternProperties {pattern!r} removed")
        else:
            errs += sub(schema, new_pat[pattern], f"{path}{{{pattern}}}")
    for pattern in sorted(set(new_pat) - set(old_pat)):
        errs.append(f"{path}: patternProperties {pattern!r} added")

    # -- composite keywords ------------------------------------------------
    for kw in ("anyOf", "oneOf", "allOf"):
        old_branches, new_branches = old.get(kw), new.get(kw)
        if old_branches is None and new_branches is None:
            continue
        old_branches, new_branches = old_branches or [], new_branches or []
        # every legacy branch must still have a compatible branch
        for i, ob in enumerate(old_branches):
            tries = [sub(ob, nb, f"{path}.{kw}[{i}]") for nb in new_branches]
            if not tries or all(tries):
                errs.append(f"{path}.{kw}[{i}]: no compatible branch in current schema")
                errs += min(tries, key=len, default=[])  # the closest branch's reasons
        if kw == "anyOf" and "anyOf" not in old:
            # an anyOf added to a node that had none must have a branch that
            # accepts everything the legacy node accepted
            if not any(not sub(old, nb, f"{path}.anyOf+") for nb in new_branches):
                errs.append(f"{path}.anyOf: added with no branch accepting the legacy schema")
        if kw != "anyOf":
            # an added allOf branch is an extra constraint; an added oneOf
            # branch can make a valid instance match twice
            for j, nb in enumerate(new_branches):
                if not any(not sub(ob, nb, f"{path}.{kw}[{j}]") for ob in old_branches):
                    errs.append(f"{path}.{kw}[{j}]: branch added in current schema")

    # -- array keywords ----------------------------------------------------
    if "items" in old or "items" in new:
        errs += sub(old.get("items", {}), new.get("items", {}), f"{path}[]")
    old_prefix, new_prefix = old.get("prefixItems", []), new.get("prefixItems", [])
    for i in range(max(len(old_prefix), len(new_prefix))):
        o = old_prefix[i] if i < len(old_prefix) else old.get("items", {})
        n = new_prefix[i] if i < len(new_prefix) else new.get("items", {})
        errs += sub(o, n, f"{path}[{i}]")

    # -- properties and required ------------------------------------------
    old_props = old.get("properties", {})
    new_props = new.get("properties", {})
    old_req, new_req = set(old.get("required", [])), set(new.get("required", []))
    if output:
        for name in sorted(old_req - new_req):
            errs.append(f"{path}.{name}: required field is no longer required")
    for name in sorted(new_req - old_req):
        if name in old_props:
            errs.append(f"{path}.{name}: optional property became required")
        else:
            errs.append(f"{path}.{name}: new property must be optional")
    for name, schema in old_props.items():
        if name not in new_props:
            errs.append(f"{path}.{name}: legacy property removed")
            continue
        errs += sub(schema, new_props[name], f"{path}.{name}")
    if old_extra is not False:
        # On an object that was not closed, a legacy instance may already carry
        # an added key, with any value the legacy value schema (or nothing)
        # allowed: the added property must still accept it.
        legacy_value = old_extra if isinstance(old_extra, dict) else {}
        for name in sorted(set(new_props) - set(old_props)):
            errs += sub(legacy_value, new_props[name], f"{path}.{name}")
    return errs
